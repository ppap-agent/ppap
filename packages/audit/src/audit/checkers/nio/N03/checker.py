"""Control-plan stage, required fields and cross-file comparisons."""

import re
from collections.abc import Iterable
from functools import partial

from audit.checker_lib.nio.proof_shard_c import (
    CP_FIELDS,
    CP_HEADER_COLS,
    CP_HEADER_ROWS,
    CP_PFMEA_FIELDS,
    CP_REQUIRED_HEADINGS,
    FLOW,
    FLOW_FIELDS,
    PFMEA,
    PFMEA_HEADER_PATTERNS,
    PFMEA_MEASURE_FIELDS,
    PLAN,
    SCL,
    SCL_FIELDS,
    LocatedRow,
    Proof,
    Rows,
    cell,
    cp_detail,
    cp_header_locations,
    cp_header_value,
    cp_sheet,
    cross_rows,
    cross_witnesses,
    file_source,
    flow_sheet,
    is_cp_operation_header,
    is_flow_header,
    matching_cp_steps,
    normalize_key,
    operation_key,
    operation_label,
    part_identity,
    pfmea_sheet,
    read_clause,
    related,
    require_cross_rows,
    scl_entries,
    scl_sheet,
    selected_stages,
    span,
    stage_cells,
    stage_graphic,
    workbook,
)
from audit.clauses import Original, PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.models import EvidenceSource, ExcelCell, FileSpan, PdfCell, PdfPage, WordCell
from audit.proofs import ClauseProof, InSetExpect, NonEmptyExpect, PointOutcome, RelationCriterion, RowPresence, ValueComparison, Violated
from audit.tools.audit_ir import RawFact, Read, Unread
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedRows, open_carrier_workbook, undetermined_unread, unique_point_id, violated_scope
from audit.tools.compare import contains_match, normalized_text_key
from audit.tools.layout_extractors import DetailRow

_CONDITIONAL_SPECIAL = InSetExpect(allowed=("关键特殊特性", "重要特殊特性", "[G]", "[Z]", "[SC]", "[CC]", "SC", "CC"), compact_match=False)
_SPECIAL_MARK = re.compile(r"\b(CC|SC|KPC|KCC)\b|[★☆◇◆●]", re.IGNORECASE)
_OPERATION_FIELDS = ("operation_no", "operation_name")
_MEASURES = {
    "current_prevention_control": "现行预防控制",
    "current_detection_control": "现行探测控制",
    "legacy_prevention_control": "预防控制",
    "legacy_detection_control": "探测措施",
}
_SCL_COMPARISON = RelationCriterion(left_role="控制计划", right_role="特殊特性清单", target_side="left", comparison=ValueComparison.NORMALIZED_CONTAINMENT)
_SCL_MEASURES = (
    ("measurement_technique", "control_method", "评价测量技术与控制方法"),
    ("sample_size", "sample_size", "数量与样本数"),
    ("frequency", "frequency", "频率与频次"),
)


@clause("N03:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N03:1", PLAN, "在表头勾选生产、批量生产、量产或SOP") as proof:
        carrier = proof.carrier
        if carrier.issue is not None:
            return proof.finish()
        unpaired: list[EvidenceSource] = []
        for sheet in workbook(carrier).worksheets:
            cells = stage_cells(sheet, range(1, min(CP_HEADER_ROWS, sheet.max_row) + 1), max_columns=CP_HEADER_COLS)
            chosen, stray, options = selected_stages(cells)
            if "production" in chosen:
                proof.met(*(cell(carrier, sheet, row, col).source for row, col in chosen["production"]), summary="生产阶段已勾选")
                return proof.finish()
            area = span(carrier, sheet, end=min(CP_HEADER_ROWS, sheet.max_row), right=min(CP_HEADER_COLS, sheet.max_column))
            if chosen:
                proof.miss("只勾选了非生产/SOP阶段", area, *(cell(carrier, sheet, row, col).source for positions in chosen.values() for row, col in positions))
                return proof.finish()
            if not options:
                if stray:
                    unpaired.append(area)
                continue
            graphic = stage_graphic(carrier, sheet, options)
            if graphic is not None:
                selected, sources = graphic
                if selected is True:
                    proof.met(*sources, summary="原件生产阶段勾选已确认")
                elif selected is False:
                    proof.miss("原件生产/SOP阶段未勾选", *sources)
                else:
                    proof.gap("原件阶段区域中的生产/SOP勾选无法确认", *sources)
            elif carrier.source_format == "pdf":
                proof.gap("尚未从PDF原件确认实际阶段勾选", area)
            elif stray:
                proof.gap("表头有勾选符号，但旁边没有可识别的控制计划类型文字", area)
            else:
                proof.miss("未勾选任何控制计划类型", area)
            return proof.finish()
        if unpaired:
            proof.gap("表头有勾选符号，但旁边没有可识别的控制计划类型文字", *unpaired)
        else:
            proof.miss("未检测到任何适用阶段信息", *(span(carrier, sheet, end=min(CP_HEADER_ROWS, sheet.max_row)) for sheet in workbook(carrier).worksheets))
        return proof.finish()


_open_plan = partial(open_carrier_workbook, doc_type=PLAN)
_ROLES = {"特殊特性分类": "special", "产品": "product", "过程": "process", "控制方法": "method", "频率/频次": "frequency"}


def _detail_rows(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...], kind: str) -> SelectedRows:
    tables = []
    rows = []
    layout: list[PointOutcome] = []
    for sheet in workbook(carrier).worksheets:
        table = cp_detail(carrier, sheet, kind)
        if table is None:
            continue
        tables.append(table)
        for row in table.rows:
            point = f"{sheet.title}!R{row.index}"
            fields: dict[str, RawFact[object]] = {}
            for name in columns:
                item = row.fields[_ROLES[name]]
                if item.unread:
                    layout.append(undetermined_unread(carrier, point_id=point, scope_label=name, reason="原件字段无法读取，需人工核对", sources=(item.source,)))
                    break
                if isinstance(item.source.locator, FileSpan):
                    fields[name] = Unread("未定位到原件单元格", item.source)
                else:
                    fields[name] = carrier.translate_fact(Read(item.raw, item.source))
            else:
                rows.append((point, DetailRow(row.index, fields, {})))
        if kind == "frequency":
            break
    if not rows and not layout:
        if tables:
            observation = "控制计划数据区没有任何明细行"
            sources = cross_witnesses(*tables)
        else:
            observation = "未找到所需列：" + "、".join(columns)
            sources = tuple(span(carrier, sheet, end=min(CP_HEADER_ROWS, sheet.max_row)) for sheet in workbook(carrier).worksheets)
        layout.append(violated_scope(carrier, point_id="layout", requirement="控制计划须有对应列及明细行", observation=observation, rule_text=rule, sources=sources))
    return SelectedRows(tuple(rows), tuple(layout))


@clause("N03:2", formats=STANDARD_TABLE_FORMATS, read=_open_plan, obligations=RowPresence("蔚来", ("产品", "过程"), when=("特殊特性分类", NonEmptyExpect())))
def clause_2(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _detail_rows(carrier, rule, columns, "characteristic")


@clause("N03:3", formats=STANDARD_TABLE_FORMATS, read=_open_plan, obligations=RowPresence("蔚来", ("控制方法",), when=("特殊特性分类", _CONDITIONAL_SPECIAL)))
def clause_3(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _detail_rows(carrier, rule, columns, "method")


@clause("N03:4", formats=STANDARD_TABLE_FORMATS, read=_open_plan, obligations=RowPresence("蔚来", ("频率/频次",)))
def clause_4(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _detail_rows(carrier, rule, columns, "frequency")


@clause("N03:5", formats=STANDARD_TABLE_FORMATS)
def clause_5(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N03:5", PLAN, "填写控制计划表头字段，并勾选且只勾选一个控制计划类型") as proof:
        carrier = proof.carrier
        if carrier.issue is not None:
            return proof.finish()
        best_missing = tuple(CP_REQUIRED_HEADINGS)
        searched: list[EvidenceSource] = []
        for sheet in workbook(carrier).worksheets:
            locations = cp_header_locations(sheet)
            missing = tuple(name for name in CP_REQUIRED_HEADINGS if name not in locations)
            searched.append(span(carrier, sheet))
            if missing:
                if len(missing) < len(best_missing):
                    best_missing = missing
                continue
            for role, fields in locations.items():
                if role == "控制计划类型":
                    continue
                for row, col in fields:
                    proof.empty(role, cp_header_value(carrier, sheet, role, row, col), blank_tokens=("none",))
            stage_row, _ = locations["控制计划类型"][0]
            choices, _, _ = selected_stages(stage_cells(sheet, range(stage_row - 1, stage_row + 3), max_columns=sheet.max_column), header_check=True)
            choice_area = span(carrier, sheet, start=max(1, stage_row - 1), end=min(sheet.max_row, stage_row + 2))
            if len(choices) == 1:
                proof.met(choice_area)
            else:
                proof.miss("控制计划类型需有且仅有一个选项被勾选", choice_area)
            return proof.finish()
        proof.miss(f"缺少表头关键信息字段：{'、'.join(best_missing)}", *searched)
        return proof.finish()


@clause("N03:6", formats=STANDARD_TABLE_FORMATS)
def clause_6(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N03:6", PLAN, "过程流程图的每道工序在控制计划中应有对应编号和名称") as proof:
        carrier = proof.carrier
        if carrier.issue is not None:
            return proof.finish()
        with related(proof, batch, FLOW) as references:
            if not references:
                return proof.finish()
            reference = references[0]
            flow_ws, plan_ws = flow_sheet(reference), cp_sheet(carrier)
            if flow_ws is None:
                proof.miss("缺少过程流程图，请补充。过程流程图无法识别必要列结构", file_source(reference))
                return proof.finish()
            if plan_ws is None:
                proof.miss("缺少控制计划，请补充")
                return proof.finish()
            if not part_identity(proof, reference, (plan_ws,), (flow_ws,)):
                return proof.finish()
            flow = cross_rows(reference, FLOW_FIELDS, _OPERATION_FIELDS, sheets=(flow_ws,))
            plan = cross_rows(carrier, CP_FIELDS, _OPERATION_FIELDS, sheets=(plan_ws,))
            valid_flow = require_cross_rows(proof, flow, "过程流程图", reference)
            valid_plan = require_cross_rows(proof, plan, "控制计划", carrier)
            if valid_flow and valid_plan:
                _compare_operations(proof, flow, plan)
            return proof.finish()


def _compare_operations(proof: Proof, flow: Rows, plan: Rows) -> None:
    operations = {operation_key(row) for row in plan.rows if operation_label(row) and not is_cp_operation_header(row)}
    flow_operations = {operation_key(row): row for row in flow.rows if operation_label(row) and not is_flow_header(row)}
    if not operations or not flow_operations:
        if not plan.unread and not flow.unread:
            proof.miss("过程流程图或控制计划未提取到有效工序数据", *cross_witnesses(flow, plan))
        return
    for (number, name, label), row in flow_operations.items():
        if not name:
            found = any(number and number == cp_number for cp_number, _, _ in operations)
        else:
            found = any(
                (not number or not cp_number or number == cp_number) and (label in cp_label or cp_label in label) and (name in cp_name or cp_name in name)
                for cp_number, cp_name, cp_label in operations
                if cp_name
            )
        if found:
            continue
        if not plan.unread and not any(item.unread for item in row.fields.values()):
            proof.miss(f"PFD 工序在控制计划中未找到对应：{operation_label(row)}", *row.sources(*_OPERATION_FIELDS), *plan.sources)
    proof.met(*cross_witnesses(flow, plan))


def _pfmea_comparison(proof: Proof, batch: GroupContextInput, *, measures: bool) -> ClauseProof | PreparedProof:
    carrier = proof.carrier
    if carrier.issue is not None:
        return proof.finish()
    with related(proof, batch, PFMEA) as references:
        if not references:
            return proof.finish()
        reference = references[0]
        pfmea_ws = pfmea_sheet(reference, fallback=False)
        plan_ws = cp_sheet(carrier)
        if measures and (pfmea_ws is None or plan_ws is None):
            proof.miss("缺少PFMEA，请补充" if pfmea_ws is None else "缺少控制计划，请补充", file_source(reference))
            return proof.finish()
        aliases = PFMEA_MEASURE_FIELDS if measures else {**CP_PFMEA_FIELDS, "special_char": ["特殊特性", "Special Characteristic"]}
        pfmea = cross_rows(reference, aliases, ("process_step",), sheets=(pfmea_ws,) if pfmea_ws is not None else None)
        plan = cross_rows(carrier, CP_FIELDS, _OPERATION_FIELDS, sheets=(plan_ws,) if plan_ws is not None else None)
        valid_pfmea = require_cross_rows(proof, pfmea, "PFMEA", reference)
        valid_plan = require_cross_rows(proof, plan, "控制计划", carrier)
        if not valid_pfmea or not valid_plan:
            return proof.finish()
        left = (plan_ws,) if plan_ws is not None else workbook(carrier).worksheets
        right = (pfmea_ws,) if pfmea_ws is not None else workbook(reference).worksheets
        if not part_identity(proof, reference, left, right):
            return proof.finish()
        if measures:
            _compare_pfmea_measures(proof, pfmea, plan)
        else:
            _compare_pfmea_special(proof, pfmea, plan)
        return proof.finish()


def _compare_pfmea_special(proof: Proof, pfmea: Rows, plan: Rows) -> None:
    pfmea_special = [row for row in pfmea.rows if _SPECIAL_MARK.search(row.value("special_char")) and not any(pattern in normalize_key(row.value("process_step")) for pattern in PFMEA_HEADER_PATTERNS)]
    if "special_char" not in pfmea.headers or (not pfmea_special and not pfmea.unread and any(_SPECIAL_MARK.search(row.value("special_characteristic")) for row in plan.rows)):
        proof.miss("PFMEA文件中未找到“特殊特性”列或有效标记", *pfmea.sources, *plan.sources)
        return
    for row in pfmea_special:
        step = row.value("process_step") or row.value("operation_name")
        if not normalize_key(step):
            continue
        matches = matching_cp_steps(plan.rows, step, measures=False)
        expected = row.value("special_char")
        if any(contains_match(expected, item.value("special_characteristic")) for item in matches):
            continue
        if plan.unread or any(item.unread for item in row.fields.values()):
            continue
        if not matches:
            proof.miss(f"PFMEA工序“{step}”在控制计划中未找到对应行", *row.sources("process_step", "special_char"), *plan.sources)
        else:
            proof.miss(
                f"PFMEA工序“{step}”的特殊特性“{expected}”与控制计划不一致",
                *row.sources("process_step", "special_char"),
                *(source for item in matches for source in item.sources("special_characteristic")),
                *plan.sources,
            )
    proof.met(*cross_witnesses(pfmea, plan))


@clause("N03:7", formats=STANDARD_TABLE_FORMATS)
def clause_7(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N03:7", PLAN, "PFMEA标记的特殊特性须与控制计划中对应工序的分类一致") as proof:
        return _pfmea_comparison(proof, batch, measures=False)


def _lists(proof: Proof, batch: GroupContextInput, *, measures: bool) -> ClauseProof | PreparedProof:
    carrier = proof.carrier
    if carrier.issue is not None:
        return proof.finish()
    with related(proof, batch, SCL, single=False) as references:
        if not references:
            return proof.finish()
        sheet = cp_sheet(carrier)
        if sheet is None:
            proof.miss("缺少控制计划，请补充")
            return proof.finish()
        plan = cross_rows(carrier, CP_FIELDS, _OPERATION_FIELDS, sheets=(sheet,))
        if not plan.rows or not measures:
            if not require_cross_rows(proof, plan, "控制计划", carrier):
                return proof.finish()
        lists: list[Rows] = []
        for reference in references:
            reference_sheet = scl_sheet(reference)
            if reference_sheet is None:
                continue
            if part_identity(proof, reference, (sheet,), (reference_sheet,)):
                lists.append(cross_rows(reference, SCL_FIELDS, ("char_description",), sheets=(reference_sheet,)))
        entries = tuple(scl_entries(tuple(row for table in lists for row in table.rows)))
        if not lists:
            if not proof.outcomes:
                proof.miss("缺少特殊特性清单，请补充", *(file_source(item) for item in references))
        elif not entries:
            issues = tuple(source for table in lists for source in table.unread)
            if issues:
                proof.gap("特殊特性清单有无法读取的比对单元格", *issues)
            else:
                proof.miss("特殊特性清单未提取到有效特性项", *cross_witnesses(*lists))
        else:
            if measures:
                _compare_scl_measures(proof, plan, lists, entries, {item.file_version_id: item for item in (carrier, *references)})
            else:
                _compare_scl_characteristics(proof, plan, entries)
                proof.met(*cross_witnesses(plan, *lists))
        return proof.finish()


def _plan_features(rows: tuple[LocatedRow, ...]):
    for row in rows:
        category = row.value("special_characteristic")
        if not category:
            continue
        for role, label in (("product", "产品"), ("process", "过程")):
            name = row.value(role)
            if name:
                yield role, label, name, category, row


def _compare_scl_characteristics(proof: Proof, plan: Rows, entries: tuple[tuple[str, LocatedRow], ...]) -> None:
    keys = {normalize_key(f"【{label}】【{category}】{name}：{row.value('spec_tolerance')}") for _, label, name, category, row in _plan_features(plan.rows)}
    seen: set[str] = set()
    for display, row in entries:
        key = normalize_key(display)
        if key not in keys and key not in seen and not plan.unread and not any(value.unread for value in row.fields.values()):
            proof.miss(f"特殊特性清单中存在特性未在控制计划中体现：{display}", *row.sources(), *plan.sources)
        seen.add(key)


@clause("N03:8", formats=STANDARD_TABLE_FORMATS)
def clause_8(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N03:8", PLAN, "控制计划应覆盖特殊特性清单中的产品和过程特性") as proof:
        return _lists(proof, batch, measures=False)


def _compare_pfmea_measures(proof: Proof, pfmea: Rows, plan: Rows) -> None:
    for row in pfmea.rows:
        step = row.value("process_step")
        if not step:
            continue
        matches = matching_cp_steps(plan.rows, step, measures=True)
        if not matches:
            continue
        for role, label in _MEASURES.items():
            measure = row.value(role)
            if not measure or any(contains_match(measure, item.value("measurement_technique")) for item in matches):
                continue
            if any(item.fields.get("measurement_technique") is not None and item.fields["measurement_technique"].unread for item in matches):
                continue
            proof.miss(
                f"工序“{step}”的PFMEA{label}“{measure}”未在CP评价测量技术体现",
                *row.sources("process_step", role),
                *(source for item in matches for source in item.sources("measurement_technique")),
                *plan.sources,
            )
    proof.met(*cross_witnesses(pfmea, plan))


@clause("N03:9", formats=STANDARD_TABLE_FORMATS)
def clause_9(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N03:9", PLAN, "在控制计划对应工序的评价测量技术中体现PFMEA的预防和探测措施") as proof:
        return _pfmea_comparison(proof, batch, measures=True)


def _scl_operand(row: LocatedRow, field: str, carriers: dict[str, CarrierWorkbook]) -> Read[str] | Unread | None:
    cell = row.fields.get(field)
    if cell is None:
        return None
    loc = cell.source.locator
    located = isinstance(loc, (ExcelCell, PdfCell, WordCell)) or isinstance(loc, PdfPage) and loc.region is not None
    if cell.unread or (not cell.text and not located):
        return Unread("比对字段在原件中未能核实", cell.source)
    fact = carriers[cell.source.file_version_id].translate_fact(Read(cell.text, cell.source))
    assert isinstance(fact, (Read, Unread))
    return fact


def _unread_feature_keys(rows: Iterable[LocatedRow], classification: str, names: tuple[str, ...], *, eligible: tuple[str, ...] = ()) -> tuple[EvidenceSource, ...]:
    gaps: list[EvidenceSource] = []
    for row in rows:
        category = row.fields.get(classification)
        if category is None or (not category.unread and (not category.text or eligible and category.text not in eligible)):
            continue
        fields = [row.fields[name] for name in names if name in row.fields]
        if any(field.text or field.unread for field in fields):
            gaps.extend(field.source for field in (category, *fields) if field.unread)
    return tuple(dict.fromkeys(gaps))


def _compare_scl_measures(proof: Proof, plan: Rows, lists: list[Rows], entries: tuple[tuple[str, LocatedRow], ...], carriers: dict[str, CarrierWorkbook]) -> None:
    plan_key_gaps = _unread_feature_keys(plan.rows, "special_characteristic", ("product", "process"))
    list_key_gaps = _unread_feature_keys((row for table in lists for row in table.rows), "char_class", ("char_description",), eligible=("产品", "过程"))
    if plan_key_gaps or list_key_gaps:
        proof.gap("特性行的分类或名称未能核实", *plan_key_gaps, *list_key_gaps)
    scl_index: dict[tuple[str, str], list[LocatedRow]] = {}
    for _, row in entries:
        name = normalized_text_key(row.value("char_description"))
        if name:
            scl_index.setdefault((normalized_text_key(row.value("char_class")), name), []).append(row)
    cp_features = tuple(_plan_features(plan.rows))
    plan_keys = {(label, normalized_text_key(name)) for _, label, name, _, _ in cp_features}
    for key, rows in scl_index.items():
        if key not in plan_keys and not plan_key_gaps:
            for row in rows:
                proof.miss(f"特殊特性清单中有特性未在控制计划中体现：{row.value('char_description')}", *row.sources("char_class", "char_description"), *plan.sources)
    for role, label, name, _, row in cp_features:
        operands = {field: _scl_operand(row, field, carriers) for field in ("measurement_technique", "sample_size", "frequency", "spec_tolerance")}
        unread = [fact.source for fact in operands.values() if isinstance(fact, Unread) and fact.source is not None]
        populated = any(isinstance(fact, Read) and fact.raw for fact in operands.values())
        if not populated and not unread:
            continue
        matches = scl_index.get((label, normalized_text_key(name)))
        if not matches:
            if not populated:
                proof.gap("控制计划行是否需要比对尚未确认", *unread)
            elif not list_key_gaps:
                proof.miss(f"控制计划的{label}特性“{name}”在特殊特性清单中未找到对应项", *row.sources(role, "special_characteristic"), *(source for table in lists for source in table.sources))
            continue
        for match in matches:
            proof.met(*row.sources(role, "special_characteristic"), *match.sources("char_class", "char_description"))
            for cp_field, scl_field, field_name in _SCL_MEASURES:
                left, right = operands[cp_field], _scl_operand(match, scl_field, carriers)
                if left is None or right is None:
                    continue
                if blanks := tuple(fact.source for fact in (left, right) if isinstance(fact, Read) and not normalized_text_key(fact.raw)):
                    proof.met(*blanks, summary="任一方为空的项不比对")
                    continue
                if isinstance(left, Unread) or isinstance(right, Unread):
                    proof.gap(f"“{field_name}”的比较值未能核实", *(fact.source for fact in (left, right) if isinstance(fact, Unread) and fact.source is not None))
                    continue
                relation = _SCL_COMPARISON.checkpoint(unique_point_id(proof.points, cp_field), field_name, left=left, right=right)
                proof.relation_checks.append(relation)
                if relation.evaluate():
                    proof.met(left.source, right.source)
                else:
                    proof.outcomes.append(Violated(defect=relation.violation()))


@clause("N03:10", formats=STANDARD_TABLE_FORMATS, field_criteria={_SCL_COMPARISON.left_role: _SCL_COMPARISON})
def clause_10(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N03:10", PLAN, "对应特性的评价测量技术、数量和频率须与清单中的控制方法、样本数和频次一致") as proof:
        return _lists(proof, batch, measures=True)
