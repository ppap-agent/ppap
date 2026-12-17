"""Control observations and coverage."""

from __future__ import annotations

import re
from collections.abc import Iterable

from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_lib.nio.proof_shard_c import (
    CP_FIELDS,
    CP_HEADER_COLS,
    CP_HEADER_ROWS,
    CP_PFMEA_FIELDS,
    CP_REQUIRED_HEADINGS,
    CP_RIGHT_HEADINGS,
    PFMEA,
    PFMEA_HEADER_PATTERNS,
    PFMEA_MEASURE_FIELDS,
    PLAN,
    SCL,
    SCL_FIELDS,
    cell,
    cp_column,
    cp_column_near,
    cp_header_locations,
    cp_header_value,
    cp_repeated_header,
    cp_sheet,
    cp_special_column,
    cp_wide_section,
    file_source,
    has_business_text,
    merge_at,
    merged_cell,
    normalize_key,
    pfmea_sheet,
    scl_sheet,
    selected_stages,
    span,
    stage_cells,
    stage_graphic,
    workbook,
)
from audit.clauses import PreparedProof, SearchInput
from audit.contracts import GroupContextInput
from audit.engine.checkers.control_plan_section_headers import detail_section_header_merge, detail_table_bounds
from audit.kernel.process_register import LocatedRow, Proof, Rows, _original_scope, cross_rows, cross_witnesses, matching_cp_steps, part_identity, read_clause, related, require_cross_rows, scl_entries
from audit.models import EvidenceSource, ExcelCell, FileSpan, PdfCell, PdfPage, WordCell
from audit.proofs import (
    ClauseProof,
    ListCoverage,
    PfmeaCoverage,
    PointOutcome,
    ReadScope,
    RelationCriterion,
    SheetDomain,
    StageSelection,
    Violated,
)
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    CheckedOptions,
    FormValue,
    SelectedRows,
    undetermined_unread,
    unique_point_id,
    violated_scope,
)
from audit.tools.compare import contains_match, normalized_text_key
from audit.tools.layout_extractors import DetailRow
from audit.tools.scan_transcription import UNREADABLE

_SPECIAL_MARK = re.compile(r"\b(CC|SC|KPC|KCC)\b|[★☆◇◆●]", re.IGNORECASE)

_OPERATION_FIELDS = ("operation_no", "operation_name")

_MEASURES = {
    "current_prevention_control": "现行预防控制",
    "current_detection_control": "现行探测控制",
    "legacy_prevention_control": "预防控制",
    "legacy_detection_control": "探测措施",
}

_SCL_MEASURES = (
    ("measurement_technique", "control_method", "评价测量技术与控制方法"),
    ("sample_size", "sample_size", "数量与样本数"),
    ("frequency", "frequency", "频率与频次"),
)

_ROLES = {"特殊特性分类": "special", "产品": "product", "过程": "process", "控制方法": "method", "频率/频次": "frequency"}


def cp_detail(carrier: CarrierWorkbook, sheet: Worksheet, domain: SheetDomain) -> Rows | None:
    """Read one CP detail layout, with explicit merged section and page-header exclusions."""
    positions: dict[str, tuple[int | None, int | None]]
    if domain is SheetDomain.FREQUENCY:
        positions = {"frequency": cp_column(sheet, ["频率", "频次", "频度"], ["freq"])}
    else:
        special_row, special_col = cp_special_column(sheet)
        if special_row is None or special_col is None:
            return None
        positions = {"special": (special_row, special_col)}
        if domain is SheetDomain.METHODS:
            positions["method"] = cp_column(sheet, ["控制方法"], ["controlmethod", "control method"], exclude_cols={special_col})
        else:
            char_row, char_col = cp_column(sheet, ["特性"], ["characteristic"], exclude_cols={special_col})
            if char_row is None or char_col is None:
                return None
            options = {"anchor_row": max(special_row, char_row), "anchor_col": min(special_col, char_col)}
            product_row, product_col = cp_column_near(sheet, **options, cn_keywords=["产品"], en_keywords=["product"], exclude_cols={special_col})
            positions["product"] = product_row, product_col
            positions["process"] = cp_column_near(sheet, **options, cn_keywords=["过程"], en_keywords=["process"], exclude_cols={special_col, product_col} if product_col else {special_col})
            positions["characteristic"] = char_row, char_col
    concrete: dict[str, tuple[int, int]] = {}
    for role, (row, col) in positions.items():
        if row is None or col is None:
            return None
        concrete[role] = row, col
    header = min(row for row, _ in concrete.values())
    end = sheet.max_row
    left, right = detail_table_bounds(sheet, header_row=header, columns=(col for _, col in concrete.values()))
    headers = {role: cell(carrier, sheet, row, col).source for role, (row, col) in concrete.items()}
    anchor_role = "frequency" if domain is SheetDomain.FREQUENCY else "special"
    anchor_row, anchor_col = concrete[anchor_role]
    area = merge_at(sheet, anchor_row, anchor_col)
    number = max(max(row for row, _ in concrete.values()), area.max_row if area else anchor_row) + 1
    rows: list[LocatedRow] = []
    while number <= end:
        if any(isinstance(item.value, str) and "备注" in item.value.replace(" ", "") for item in sheet[number]):
            end = number - 1
            break
        if cp_repeated_header(sheet, number):
            number += 1
            continue
        section = detail_section_header_merge(sheet, number, table_left=left, table_right=right)
        if section is not None:
            number = section.max_row + 1
            continue
        if domain is SheetDomain.FREQUENCY and cp_wide_section(sheet, number, table_left=left, table_right=right, required_col=anchor_col):
            number += 1
            continue
        values = {role: merged_cell(carrier, sheet, number, col) for role, (_, col) in concrete.items() if role != "characteristic"}
        if domain is SheetDomain.FREQUENCY:
            include = any(has_business_text(sheet.cell(number, col).value) for col in range(left, right + 1)) or values["frequency"].unread
        else:
            physical_columns = {col for role, (_, col) in concrete.items() if role != "characteristic"}
            include = any(sheet.cell(number, col).value is not None for col in {left, *physical_columns}) or any(item.present(()) or item.unread for item in values.values())
        if include:
            rows.append(LocatedRow(number, values))
        area = merge_at(sheet, number, anchor_col) if domain is SheetDomain.FREQUENCY else None
        number = area.max_row + 1 if area is not None else number + 1
    return Rows(tuple(rows), _original_scope(span(carrier, sheet, start=header, end=max(header, end), left=left, right=right)), headers, (sheet, header))


def detail_rows(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...], domain: SheetDomain) -> SelectedRows:
    tables = []
    rows = []
    layout: list[PointOutcome] = []
    for sheet in workbook(carrier).worksheets:
        table = cp_detail(carrier, sheet, domain)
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
        if domain is SheetDomain.FREQUENCY:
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


_STAGE = "控制计划类型"

_STAGES = {"prototype": "样件", "pre_launch": "试生产", "production": "生产"}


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
            if pfmea_ws is None:
                proof.missing_sheet(reference, "缺少PFMEA，请补充")
            if plan_ws is None:
                proof.missing_sheet(carrier, "缺少控制计划，请补充")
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
        if not part_identity(proof, reference, left, right, batch=batch, target_role="控制计划", peer_doc_type=PFMEA):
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


def _lists(proof: Proof, batch: GroupContextInput, comparison: RelationCriterion | None) -> ClauseProof | PreparedProof:
    carrier = proof.carrier
    if carrier.issue is not None:
        return proof.finish()
    with related(proof, batch, SCL, single=False) as references:
        if not references:
            return proof.finish()
        sheet = cp_sheet(carrier)
        if sheet is None:
            proof.missing_sheet(carrier, "缺少控制计划，请补充")
            return proof.finish()
        plan = cross_rows(carrier, CP_FIELDS, _OPERATION_FIELDS, sheets=(sheet,))
        if not plan.rows or comparison is None:
            if not require_cross_rows(proof, plan, "控制计划", carrier):
                return proof.finish()
        lists: list[Rows] = []
        for reference in references:
            reference_sheet = scl_sheet(reference)
            if reference_sheet is None:
                if reference.source_format == "pdf":
                    proof.missing_sheet(reference, "缺少特殊特性清单，请补充")
                continue
            if part_identity(proof, reference, (sheet,), (reference_sheet,), batch=batch, target_role="控制计划", peer_doc_type=SCL):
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
            if comparison is not None:
                _compare_scl_measures(proof, plan, lists, entries, comparison, {item.file_version_id: item for item in (carrier, *references)})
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


def _compare_scl_measures(proof: Proof, plan: Rows, lists: list[Rows], entries: tuple[tuple[str, LocatedRow], ...], comparison: RelationCriterion, carriers: dict[str, CarrierWorkbook]) -> None:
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
                relation = comparison.checkpoint(unique_point_id(proof.points, cp_field), field_name, left=left, right=right)
                proof.relation_checks.append(relation)
                if relation.evaluate():
                    proof.met(left.source, right.source)
                else:
                    proof.outcomes.append(Violated(defect=relation.violation()))


def _unread_stage(cells: tuple[tuple[int, int, str], ...], options: list[tuple[int, int, str]], distance: int = 4) -> bool:
    """Only uncertainty in an option or its neighbouring mark affects the selection."""
    unread = {(r, c) for r, c, text in cells if UNREADABLE in text}
    if not unread:
        return False
    anchors = {(r, c) for r, c, _ in options} | {(r, c) for r, c, text in cells if _STAGE in text}
    others = {(r, c) for r, c, text in cells if any(label in text for role, labels in CP_REQUIRED_HEADINGS.items() if role != _STAGE for label in labels)}
    return any(row == r and abs(c - col) <= distance and not any((r, step) in others for step in range(min(c, col) + 1, max(c, col))) for row, col in unread for r, c in anchors)


def stage(query: SearchInput[StageSelection]) -> ClauseProof | PreparedProof:
    with read_clause(query.doc, query.rule, PLAN, "在表头勾选生产、批量生产、量产或SOP") as proof:
        carrier = proof.carrier
        if carrier.issue is not None:
            return proof.finish()
        examined: list[EvidenceSource] = []
        unread = [EvidenceSource(file_version_id=carrier.file_version_id, kind="visual", locator=PdfPage(page=n)) for n in carrier.unread_pages]
        for sheet in workbook(carrier).worksheets:
            cells = stage_cells(sheet, range(1, min(CP_HEADER_ROWS, sheet.max_row) + 1), max_columns=CP_HEADER_COLS)
            chosen, stray, options = selected_stages(cells, max_distance=query.obligation.max_distance)
            if query.obligation.stage in chosen:
                proof.met(*(cell(carrier, sheet, row, col).source for row, col in chosen[query.obligation.stage]), summary="生产阶段已勾选")
                return proof.finish()
            area = span(carrier, sheet, end=min(CP_HEADER_ROWS, sheet.max_row), right=min(CP_HEADER_COLS, sheet.max_column))
            # Absence needs every candidate sheet. One verified selection is sufficient.
            examined.append(area)
            graphic = stage_graphic(carrier, sheet, options, query.optical) if options and not chosen else None
            if graphic and graphic[0] is True:
                proof.met(*graphic[1], summary="原件生产阶段勾选已确认")
                return proof.finish()
            if _unread_stage(cells, options, query.obligation.max_distance):
                unread.append(area)
            elif graphic:
                selected, sources = graphic
                (examined if selected is False else unread).extend(sources)
            elif stray or (options and not chosen and carrier.source_format == "pdf"):
                unread.append(area)
            elif chosen:
                examined.extend(cell(carrier, sheet, row, col).source for positions in chosen.values() for row, col in positions)
        if unread:
            proof.gap("控制计划类型或相邻勾选未读清，无法确认生产阶段是否勾选", *unread)
        else:
            proof.miss("表头中未找到已勾选的生产或SOP阶段", *examined)
        return proof.finish()


def headers(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, FormValue]:
    sheets = workbook(carrier).worksheets
    candidates = ((sheet, cp_header_locations(sheet)) for sheet in sheets)
    sheet, locations = max(candidates, key=lambda item: len(item[1]))
    scope = ReadScope(total=len(sheets), checked=len(sheets), searched_sources=tuple(span(carrier, s) for s in sheets))
    result: dict[str, FormValue] = {}
    for role in roles:
        if role not in locations:
            result[role] = MissingSlot(scope)
        elif role == _STAGE:
            stage_row, _ = locations[role][0]
            cells = stage_cells(sheet, range(stage_row - 1, stage_row + 3), max_columns=sheet.max_column)
            choices, _, options = selected_stages(cells, header_check=True)
            area = span(carrier, sheet, start=max(1, stage_row - 1), end=min(sheet.max_row, stage_row + 2))
            if len(choices) < 2 and _unread_stage(cells, options):
                result[role] = Unread("控制计划类型或相邻勾选未读清，无法确认是否只勾选一项", area)
            else:
                result[role] = CheckedOptions({_STAGES[name]: tuple(cell(carrier, sheet, r, c).source for r, c in positions) for name, positions in choices.items()}, area)
        else:
            facts = []
            for r, c in locations[role]:
                value = cp_header_value(carrier, sheet, role, r, c)
                fact = Unread(f"未读清{role}", value.source) if value.unread else Read(value.raw, value.source)
                facts.append(carrier.translate_fact(fact) if role in CP_RIGHT_HEADINGS else fact)
            result[role] = tuple(facts)
    return result


def risk_coverage(query: SearchInput[PfmeaCoverage]) -> ClauseProof | PreparedProof:
    with read_clause(query.doc, query.rule, PLAN, "评价测量技术应覆盖预防及探测措施" if query.obligation.compare == "measures" else "PFMEA标记的特殊特性须与控制计划中对应工序的分类一致") as proof:
        return _pfmea_comparison(proof, query.batch, measures=query.obligation.compare == "measures")


def list_coverage(query: SearchInput[ListCoverage]) -> ClauseProof | PreparedProof:
    with read_clause(
        query.doc, query.rule, PLAN, "对应特性的评价测量技术、数量和频率须与清单中的控制方法、样本数和频次一致" if query.obligation.comparison else "控制计划应覆盖特殊特性清单中的产品和过程特性"
    ) as proof:
        return _lists(proof, query.batch, query.obligation.comparison)
