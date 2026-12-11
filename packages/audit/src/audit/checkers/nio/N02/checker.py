"""PFMEA header, scores, and process-chain checks."""

import re

from audit.checker_lib.nio.proof_shard_c import (
    BLANKS,
    FLOW,
    PFMEA,
    PFMEA_CHANGE_SHEETS,
    PFMEA_FLOW_FIELDS,
    PFMEA_HEADINGS,
    PFMEA_SELF_FIELDS,
    LocatedRow,
    Proof,
    Rows,
    cell,
    cross_rows,
    cross_witnesses,
    effective_row_cell,
    file_source,
    find_label,
    flow_sheet,
    is_flow_header,
    merged_cell,
    normalize_key,
    operation_number_key,
    pfmea_detail_numbers,
    pfmea_header_value,
    pfmea_sheet,
    read_clause,
    related,
    require_cross_rows,
    span,
    workbook,
)
from audit.clauses import Original, PreparedProof, clause, quote_clause
from audit.contracts import GroupContextInput
from audit.proofs import ClauseProof, ConditionalCriterion, NonEmptyExpect
from audit.tools.audit_ir import Read, Unread, check_pfmea_score, check_scalar
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, check_calendar_day, unique_point_id
from audit.tools.compare import contains_match
from audit.tools.measurement_formula import ScoreOperands
from audit.tools.pfmea_scores import PfmeaScoreFormula

_RATING_REQUIRED = NonEmptyExpect(blank_tokens=BLANKS)
_DIMENSIONS = {
    "内部": ("内部", "工厂内", "厂内"),
    "客户工厂": ("客户工厂", "主机厂", "OEM", "顾客工厂"),
    "最终用户": ("最终用户", "终端用户", "消费者"),
}
_PREFIXES = re.compile(r"[SOCsoc][:：]")
_PROCESS_CODE = re.compile(r"^\s*([A-Za-z]?\d+(?:[.\-]\d+)*)")


@clause("N02:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N02:1", PFMEA, "填写PFMEA表头的八个字段") as proof:
        if proof.carrier.issue is None:
            sheet = pfmea_sheet(proof.carrier)
            if sheet is None:
                proof.miss("未找到PFMEA工作表")
            else:
                for label, aliases in PFMEA_HEADINGS.items():
                    value = pfmea_header_value(proof.carrier, sheet, aliases)
                    if value is None:
                        proof.miss(f"缺少“{label}”字段", span(proof.carrier, sheet), requirement=f"填写“{label}”字段")
                    else:
                        proof.empty(label, value)
        return proof.finish()


@clause("N02:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N02:2", PFMEA, "PFMEA开始日期和修订日期应分别与变更履历首、末行修订日期一致") as proof:
        carrier = proof.carrier
        if carrier.issue is not None:
            return proof.finish()
        sheet = pfmea_sheet(carrier)
        history = next((s for s in workbook(carrier).worksheets if any(key in normalize_key(s.title) for key in PFMEA_CHANGE_SHEETS)), None)
        if sheet is None or history is None:
            proof.miss("未找到PFMEA工作表" if sheet is None else "未找到变更履历工作表")
            return proof.finish()
        date_label = find_label(history, ("修订日期", "日期", "date", "时间", "time"))
        if date_label is None:
            proof.miss("变更履历工作表中缺少修订日期列", span(carrier, history))
            return proof.finish()
        header_row, column = date_label
        dates = []
        for number in range(header_row + 1, history.max_row + 1):
            value = cell(carrier, history, number, column)
            observed = carrier.translate_fact(Unread("履历日期无法读取", value.source) if value.unread else Read(value.raw, value.source))
            if isinstance(observed, Unread) or isinstance(observed, Read) and value.present():
                dates.append(observed)
        if not dates:
            proof.miss("变更履历工作表中修订日期列无有效数据", span(carrier, history, left=column, right=column))
            return proof.finish()
        for label, expected, endpoint in (("PFMEA开始日期", dates[0], "第一行"), ("PFMEA修订日期", dates[-1], "最后一行")):
            actual = pfmea_header_value(carrier, sheet, PFMEA_HEADINGS[label])
            if actual is None:
                proof.miss(f"PFMEA工作表中缺少“{label}”字段", span(carrier, sheet))
            else:
                # This template also allows a date after its own label in one cell.
                prefix, separator, suffix = actual.source.excerpt.replace("：", ":").partition(":")
                inline = prefix.strip() if separator and suffix.strip() == actual.text and any(key in normalize_key(prefix) for key in PFMEA_HEADINGS[label]) else None
                target = Unread("表头日期无法读取", actual.source) if actual.unread else Read(actual.raw, actual.source, inline_label=inline)
                checked = check_calendar_day(
                    carrier,
                    target,
                    expected,
                    point_id=unique_point_id(proof.points, "date"),
                    field=label,
                    authority_role=f"变更履历中{endpoint}修订日期",
                    rule_text=quote_clause(proof.rule_text, label),
                )
                proof.outcomes.extend(checked.outcomes)
                proof.target_checks.extend(checked.target_checks)
        return proof.finish()


@clause("N02:3", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N02:3", PFMEA, "过程项功能填写内部、客户工厂、最终用户三个维度，或分别标注S、O、C") as proof:
        carrier = proof.carrier
        if carrier.issue is not None:
            return proof.finish()
        sheet = pfmea_sheet(carrier)
        heading = find_label(sheet, ("过程项功能", "过程名称的功能", "过程项目的功能", "过程步骤的功能")) if sheet is not None else None
        if heading is None or sheet is None:
            proof.miss("PFMEA工作表中缺少过程项功能字段", *((span(carrier, sheet),) if sheet is not None else ()))
            return proof.finish()
        header, column = heading
        numbers = tuple(pfmea_detail_numbers(sheet, heading))
        label = cell(carrier, sheet, header, column)
        use_soc = any(name in normalize_key(label.text) for name in ("过程名称的功能", "过程步骤的功能")) or any(_PREFIXES.search(cell(carrier, sheet, number, column).text) for number in numbers[:20])
        for number in numbers:
            value = merged_cell(carrier, sheet, number, column)
            if value.unread:
                proof.gap("过程项功能无法确认", value.source)
                continue
            if not value.present():
                if use_soc:
                    continue
                proof.empty("过程项功能", value)
                continue
            text = value.text.replace(" ", "")
            if use_soc:
                missing = sorted({"S", "O", "C"} - {token[0].upper() for token in _PREFIXES.findall(text)})
            else:
                missing = [name for name, aliases in _DIMENSIONS.items() if not any(alias in text for alias in aliases)]
            if missing:
                proof.miss(f"过程项功能缺少维度“{'、'.join(missing)}”", value.source)
        return proof.finish(label.source, span(carrier, sheet, left=column, right=column))


def _check_scores(proof: Proof, formula: PfmeaScoreFormula) -> ClauseProof | PreparedProof:
    carrier = proof.carrier
    if carrier.issue is not None:
        return proof.finish()
    severity = formula == PfmeaScoreFormula.MAX_SEVERITY
    sheet = pfmea_sheet(carrier)
    content_label, score_label = ("失效影响", "严重度") if severity else ("现行探测控制", "探测度")
    content_aliases = ("失效影响", "失效影响（fe）") if severity else ("现行探测控制", "探测措施")
    content = find_label(sheet, content_aliases) if sheet is not None else None
    score = find_label(sheet, (score_label,)) if sheet is not None else None
    if sheet is None or content is None or score is None:
        omitted = "PFMEA工作表" if sheet is None else content_label if content is None else score_label
        proof.miss(f"缺少“{omitted}”", *((span(carrier, sheet),) if sheet is not None else ()))
        return proof.finish()
    for number in pfmea_detail_numbers(sheet, content):
        measure = cell(carrier, sheet, number, content[1])
        actual = cell(carrier, sheet, number, score[1])
        if not any(value.unread or value.present() for value in (measure, actual)):
            continue
        measure = effective_row_cell(carrier, sheet, number, content[1], measure)
        actual = effective_row_cell(carrier, sheet, number, score[1], actual)
        if measure.unread or actual.unread:
            proof.gap(f"“{content_label}”或“{score_label}”无法确认", measure.source, actual.source)
            continue
        required = check_scalar(
            Read(actual.raw, actual.source), _RATING_REQUIRED, field=score_label, point_id=unique_point_id(proof.points, f"{score_label}-{number}-填写"), rule_quote=proof.rule_text
        )
        proof.outcomes.extend(required.outcomes)
        proof.target_checks.extend(required.target_checks)
        scores, error = formula.scores(measure.text) if measure.present() else ((), f"“{content_label}”为空")
        if error:
            proof.miss(error, measure.source, actual.source)
            continue
        if required.status != "PASS":
            continue
        try:
            int(actual.text)
        except ValueError:
            proof.miss(f"“{score_label}”分值“{actual.text}”不是有效整数", actual.source)
            continue
        operands = ScoreOperands(formula=formula, description=measure.source, scores=scores)
        checked = check_pfmea_score(Read(actual.raw, actual.source), operands, point_id=unique_point_id(proof.points, f"{score_label}-{number}"), field=score_label, rule_quote=proof.rule_text)
        proof.outcomes.extend(checked.outcomes)
        proof.target_checks.extend(checked.target_checks)
    return proof.finish(span(carrier, sheet))


@clause("N02:4", formats=STANDARD_TABLE_FORMATS, field_criteria={"严重度": (ConditionalCriterion(_RATING_REQUIRED), PfmeaScoreFormula.MAX_SEVERITY)})
def clause_4(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N02:4", PFMEA, "填写三个失效影响维度及其分值，严重度取最大值") as proof:
        return _check_scores(proof, PfmeaScoreFormula.MAX_SEVERITY)


@clause("N02:5", formats=STANDARD_TABLE_FORMATS, field_criteria={"探测度": (ConditionalCriterion(_RATING_REQUIRED), PfmeaScoreFormula.MIN_DETECTION)})
def clause_5(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N02:5", PFMEA, "填写各探测措施的分值，探测度取最小值") as proof:
        return _check_scores(proof, PfmeaScoreFormula.MIN_DETECTION)


def _process_steps(proof: Proof, flow: Rows, pfmea: Rows) -> None:
    steps = {normalize_key(row.value("process_step")): row for row in pfmea.rows if row.value("process_step")}
    operations: dict[str, tuple[str, LocatedRow]] = {}
    for row in flow.rows:
        name, number = row.value("operation_name"), row.value("operation_no")
        display = f"{number} {name}".strip()
        if display and not is_flow_header(row):
            operations.setdefault(normalize_key(display), (display, row))
    if not operations or not steps:
        if not flow.unread and not pfmea.unread:
            proof.miss("PFD或PFMEA未提取到有效工序数据", *cross_witnesses(flow, pfmea))
        return
    for key, (display, row) in operations.items():
        code = operation_number_key(row.value("operation_no"))
        matches = []
        for step_key, step in steps.items():
            step_code = _PROCESS_CODE.match(step.value("process_step"))
            if code and step_code and code != operation_number_key(step_code[1]):
                continue
            if key in step_key or step_key in key:
                matches.append(step)
        if not matches and not pfmea.unread and not any(item.unread for item in row.fields.values()):
            proof.miss(f"PFD工序“{display}”在PFMEA过程步骤中未找到对应行", *row.sources("operation_no", "operation_name"), *pfmea.sources)
    if not proof.outcomes:
        proof.met(*cross_witnesses(flow, pfmea))


def _has_special(value: str, types: str) -> bool:
    return re.search(rf"(?<![a-z0-9])(?:{types})(?![a-z0-9])", value.lower()) is not None


def _special_characteristics(proof: Proof, flow: Rows, pfmea: Rows) -> None:
    flow_marked = [(row, any(_has_special(row.value(role), "cc|sc") for role in ("product_char_type", "process_char_type"))) for row in flow.rows if row.value("operation_name")]
    pfmea_marked = [(row, _has_special(row.value("special_char"), "cc|sc|kpc|kcc")) for row in pfmea.rows if row.value("process_step")]
    if not any(marked for _, marked in pfmea_marked):
        if not pfmea.unread:
            proof.miss("PFMEA中未找到“特殊特性”列或有效标记", *pfmea.sources)
        return
    for row, marked in flow_marked:
        if not marked:
            continue
        name = row.value("operation_name")
        matched = [step for step, special in pfmea_marked if special and contains_match(name, step.value("process_step"))]
        if not matched and not pfmea.unread:
            proof.miss(f"PFD工序“{name}”有特殊特性，但PFMEA对应行未标注特殊特性", *row.sources("operation_name", "product_char_type", "process_char_type"), *pfmea.sources)
    for row, marked in pfmea_marked:
        if not marked:
            continue
        name = row.value("process_step")
        matched_flow = [(step, special) for step, special in flow_marked if contains_match(name, step.value("operation_name"))]
        if not any(special for _, special in matched_flow) and not flow.unread:
            description = "PFD对应工序未标注CC/SC" if matched_flow else "PFD中未找到对应工序"
            proof.miss(f"PFMEA过程步骤存在特殊特性：{name}，{description}", *row.sources("process_step", "special_char"), *flow.sources)
    if not proof.outcomes:
        proof.met(*cross_witnesses(flow, pfmea))


def _compare_flow(proof: Proof, batch: GroupContextInput, *, special: bool) -> ClauseProof | PreparedProof:
    carrier = proof.carrier
    if carrier.issue is not None:
        return proof.finish()
    with related(proof, batch, FLOW) as references:
        if not references:
            return proof.finish()
        reference = references[0]
        if flow_sheet(reference) is None:
            proof.miss("缺少过程流程图，请补充", file_source(reference))
            return proof.finish()
        if pfmea_sheet(carrier) is None:
            proof.miss("缺少PFMEA，请补充")
            return proof.finish()
        flow = cross_rows(reference, PFMEA_FLOW_FIELDS, ("operation_name",))
        pfmea = cross_rows(carrier, PFMEA_SELF_FIELDS, ("process_step",))
        valid_flow = require_cross_rows(proof, flow, "过程流程图", reference)
        valid_pfmea = require_cross_rows(proof, pfmea, "PFMEA", carrier)
        if valid_flow and valid_pfmea:
            (_special_characteristics if special else _process_steps)(proof, flow, pfmea)
        return proof.finish()


@clause("N02:6", formats=STANDARD_TABLE_FORMATS)
def clause_6(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N02:6", PFMEA, "过程流程图中每一项工序都应在PFMEA过程步骤中有对应记录") as proof:
        return _compare_flow(proof, batch, special=False)


@clause("N02:7", formats=STANDARD_TABLE_FORMATS)
def clause_7(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N02:7", PFMEA, "过程流程图与PFMEA的对应工序应标注同为特殊特性的项目") as proof:
        return _compare_flow(proof, batch, special=True)
