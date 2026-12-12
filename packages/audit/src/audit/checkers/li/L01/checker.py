"""Li Auto full-functional inspection report."""

import re
from collections.abc import Iterator
from decimal import Decimal
from functools import partial

from audit.checker_lib.li.proof_shard_a import (
    DIMENSION,
    DIMENSION_FOOTER,
    IMPORTANCE_CHECKS,
    TEXT_BLANKS,
    CellFact,
    Findings,
    Table,
    compact,
    dimension_groups,
    footer_value,
    importance_visual,
    locate_label,
    match_native,
    measurement_cells,
    native_measurement_defect,
    native_measurements,
    present,
    required_label,
    rule_text,
    table_grids,
    text,
)
from audit.checker_lib.report_headers import absent_header, required
from audit.clauses import PreparedProof, UnreadableOriginal, clause, quote_clause
from audit.contracts import GroupContextInput
from audit.engine.checkers.dimension_measurement_policy import (
    STRICT_OK,
    classify_quality_standard,
    comparable_unit,
    contains_strict_ok_token,
    in_unit,
    is_strict_ok_text,
    measurement_quantities,
    quantity_unit,
)
from audit.kinds import PpapDocumentType
from audit.models import PdfPage
from audit.proofs import ClauseProof, FormFields, InSetExpect, Met, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated
from audit.tools.audit_ir import RawFact, Read, Unread, check_each
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, issue_proof, open_carrier_workbook
from audit.tools.compare import split_tokens
from documents.original import Original

_DOC_TYPE = PpapDocumentType.DIMENSION_MEASUREMENT_REPORT
_REPORT = partial(open_carrier_workbook, doc_type=_DOC_TYPE)
_TITLE = InSetExpect(allowed=("全功能检验报告",))
_IMPORTANCE = "重要度区分"
_METHOD = "供方检查方法/检查工具"
_STANDARD = "判定标准"
_RESULT = "判定结果"
_DATA = "检查数据"
_ITEM = "检查项目"
_SERIAL = "序号"
_REJECTED_METHODS = {"/", "-", "—", "－", "na", "n/a", "none", "null", "／", "ok", "合格", "pass", "正确"}


@clause("L01:1", formats=STANDARD_TABLE_FORMATS, read=_REPORT, obligations=FormFields("理想", {"报告标题": _TITLE}))
def clause_1(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[object]]:
    grids, scope = table_grids(carrier, DIMENSION)
    if not grids:
        return absent_header(carrier, roles, scope)
    (role,) = roles
    label = locate_label(grids, role, _TITLE, above=DIMENSION, rows=20)
    fact = label[0].cell(*label[1]) if isinstance(label, tuple) else label
    return {role: carrier.translate_fact(fact)}


@clause("L01:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    try:
        return _check_importance(doc, batch)
    except UnreadableOriginal:
        if doc.path.suffix.lower() != ".pdf":
            raise
        return _visual_importance(doc, rule_text(doc, batch, "L01:2"))


@clause("L01:3", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check_rows(doc, batch, 3)


@clause("L01:4", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check_rows(doc, batch, 4)


@clause("L01:5", formats=STANDARD_TABLE_FORMATS)
def clause_5(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check_rows(doc, batch, 5)


@clause("L01:6", formats=STANDARD_TABLE_FORMATS, field_criteria={_DATA: STRICT_OK})
def clause_6(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check_rows(doc, batch, 6)


@clause("L01:7", formats=STANDARD_TABLE_FORMATS)
def clause_7(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check_rows(doc, batch, 7)


@clause("L01:8", formats=STANDARD_TABLE_FORMATS, read=_REPORT, obligations=required("理想", DIMENSION_FOOTER))
def clause_8(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[object]]:
    grids, scope = table_grids(carrier, DIMENSION)
    if not grids:
        return absent_header(carrier, roles, scope)
    facts = {}
    for role in roles:
        label = locate_label(grids, role, (role,))
        facts[role] = footer_value(*label) if isinstance(label, tuple) else carrier.translate_fact(label)
    return facts


def _visual_importance(doc: Original, rule: str) -> ClauseProof:
    visual = importance_visual(doc)
    value = visual.values.get("importance_single_option_checked")
    sources = visual.witnesses("importance_single_option_checked", value) or visual.sources
    if value is True and sources:
        return ClauseProof(outcomes=(Met(witnesses=sources, summary="原件“重要度区分”恰好勾选一个选项"),))
    if value is False and sources:
        scope = ReadScope(total=len(sources), checked=len(sources), searched_sources=sources)
        defect = ScopeDefect(
            point_id="importance",
            requirement="重要度区分应恰好勾选一个选项",
            observation="原件“重要度区分”没有勾选、勾选多个或缺少该字段",
            rule_quote=quote_clause(rule, _IMPORTANCE),
            scope=scope,
            sources=sources,
        )
        return ClauseProof(outcomes=(Violated(defect=defect),))
    return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="importance", scope_label=_IMPORTANCE, reason="无法确认原件“重要度区分”的勾选数量。", sources=sources)),))


def _check_importance(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    rule = rule_text(doc, batch, "L01:2")
    with _REPORT(doc) as carrier:
        if carrier.issue:
            return _visual_importance(doc, rule)
        findings = Findings(carrier, rule)
        candidates, scope = table_grids(carrier, DIMENSION)
        findings.add_scope(scope)
        if not candidates:
            findings.missing("主表", "未找到全功能检验报告主表", scope.searched_sources, DIMENSION.titles)
        else:
            marked = required_label(findings, candidates, _IMPORTANCE, (_IMPORTANCE,), rows=40, cols=30)
            if marked is not None:
                grid, label = marked
                marks = findings.read(_IMPORTANCE, grid.right_value(label, width=12))
                if marks is not None and sum(text(marks.raw).count(mark) for mark in IMPORTANCE_CHECKS) != 1:
                    findings.defect(_IMPORTANCE, "重要度区分应恰好勾选一个选项", f"重要度标记不规范（“{marks.raw}”）", marks.source)
        return findings.finish()


def _is_sequence(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return value.is_integer()
    return re.fullmatch(r"\d+(?:\.0+)?", text(value)) is not None


def _records(findings: Findings, table: Table, *, method_only: bool) -> Iterator[tuple[int, str | None, tuple[CellFact, ...], object]]:
    if method_only:
        groups: Iterator[tuple[int, str]] = iter(())
    else:
        markers = dimension_groups(table)
        if not markers:
            findings.defect("尺寸分区", "检验报告应标出尺寸或非尺寸分区", "未识别到逻辑分区标记", table.grid.region(table.header))
            return
        groups = iter(markers)
    marker = next(groups, None)
    section = None
    for row in range(1, table.grid.sheet.max_row + 1):
        if row == table.header:
            continue
        while marker is not None and marker[0] <= row:
            section = marker[1]
            marker = next(groups, None)
        serial = findings.read(_SERIAL, table.cell(row, _SERIAL))
        if serial is None or not _is_sequence(serial.raw):
            continue
        item = findings.read(_ITEM, table.cell(row, _ITEM))
        if item is None or not present(item, TEXT_BLANKS):
            continue
        cells = () if method_only else measurement_cells(table, row)
        if method_only or cells:
            yield row, section, cells, serial.raw


def _check_rows(doc: Original, batch: GroupContextInput, number: int) -> ClauseProof | PreparedProof:
    rule = rule_text(doc, batch, f"L01:{number}")
    required = {
        3: (_DATA, _STANDARD, _RESULT),
        4: (_METHOD,),
        5: (_DATA, _RESULT),
        6: (_DATA, _RESULT),
        7: (_DATA, _RESULT),
    }[number]
    with _REPORT(doc) as carrier:
        if carrier.issue:
            return issue_proof(carrier, rule_text=rule, requirement="原件应有可读的全功能检验报告主表")
        findings = Findings(carrier, rule)
        candidates, scope = table_grids(carrier, DIMENSION)
        findings.add_scope(scope)
        if not candidates:
            findings.missing("主表", "未找到全功能检验报告主表", scope.searched_sources, DIMENSION.titles)
        originals = native_measurements(doc) if number == 3 and candidates else {}
        checked = False
        for grid in candidates:
            table = findings.require_table(grid, DIMENSION, (*required, _SERIAL, _ITEM))
            if table is None:
                continue
            if number != 4 and table.columns[_DATA][1] >= table.columns[_RESULT][1]:
                findings.defect(_DATA, "检查数据列应位于判定结果列左侧", "检查数据列与判定结果列的顺序不正确", grid.region(table.header))
                continue
            for row, section, cells, serial in _records(findings, table, method_only=number == 4):
                if number == 4:
                    checked |= _check_method(findings, table.cell(row, _METHOD))
                    continue
                if section != ("非尺寸" if number == 6 else "尺寸"):
                    continue
                if number == 7:
                    _qualitative_method(findings, table, row, cells)
                    continue
                if number == 3:
                    checked |= _check_tolerance_row(findings, table, row, serial, cells, originals)
                elif number == 5:
                    _check_duplicates(findings, cells)
                elif number == 6:
                    checked = True
                    selected = [(findings.point(_DATA), carrier.translate_fact(cell)) for cell in cells]
                    findings.add_proof(check_each(selected, STRICT_OK, field=_DATA, rule_quote=rule))
        if not checked and not findings.outcomes and number in {3, 4, 6}:
            observation = {3: "未识别到可校验的尺寸区检查数据", 4: "未找到供方检查方法/检查工具列的可检查内容", 6: "未识别到非尺寸区域数据"}[number]
            findings.defect(_DATA, "至少应有一条可检查的记录", observation, *findings.searched)
        return findings.finish()


def _qualitative_method(findings: Findings, table: Table, row: int, cells: tuple[CellFact, ...]) -> None:
    known = []
    for cell in cells:
        fact = findings.carrier.translate_fact(cell)
        if isinstance(fact, Read):
            known.append(fact)
        elif isinstance(fact, Unread):
            findings.gap(_DATA, fact.reason, *((fact.source,) if fact.source else ()))
    trigger = next((fact for fact in known if contains_strict_ok_token(fact.raw)), None)
    if trigger is None:
        if known and len(known) == len(cells):
            findings.outcomes.append(Met(witnesses=tuple(fact.source for fact in known), summary="本行没有 OK 或合格项，无需核对工具"))
        return

    for fact in known:
        if not is_strict_ok_text(fact.raw):
            findings.defect(_DATA, "出现 OK 或合格的行须全部为 OK 或合格", f"该行混有其他检查数据：{fact.raw}", trigger.source, fact.source)
        else:
            findings.outcomes.append(Met(witnesses=(fact.source,), summary="本格各项均为 OK 或合格"))
    if _METHOD not in table.columns:
        findings.missing(_METHOD, "有定性检查数据的行缺少工具列", (table.grid.region(table.header),), DIMENSION.aliases[_METHOD])
        return
    method = findings.carrier.translate_fact(table.cell(row, _METHOD))
    if isinstance(method, Unread):
        findings.gap(_METHOD, method.reason, *((method.source,) if method.source else ()))
    elif isinstance(method, Read):
        if any(name in compact(method.raw) for name in ("通止规", "菲林尺", "卡板")):
            findings.outcomes.append(Met(witnesses=(trigger.source, method.source), summary="该行填写了条款允许的定性检查工具"))
        else:
            findings.defect(_METHOD, "定性检查工具须包含通止规、菲林尺或卡板", f"该行所填工具为“{method.raw}”", trigger.source, method.source)


def _check_method(findings: Findings, fact: CellFact) -> bool:
    method = findings.read(_METHOD, fact)
    if method is None or not present(method, TEXT_BLANKS):
        return False
    value = text(method.raw)
    key = compact(value).lower()
    if key in {"尺寸", "非尺寸"}:
        return False
    tokens = split_tokens(value)
    if "/" in value or "或" in value or key in _REJECTED_METHODS or (tokens and all(re.fullmatch(r"-?\d+(?:\.\d+)?", token) for token in tokens)):
        findings.defect(_METHOD, "应填写明确的检查方法或工具名称", f"方法/工具列内容不合格: {value}", method.source)
    return True


def _check_duplicates(findings: Findings, cells: tuple[CellFact, ...]) -> None:
    numbers: list[Decimal] = []
    for cell in cells:
        if isinstance(cell, Read):
            quantities = measurement_quantities(cell.raw)
            if quantities is None:
                findings.searched.append(cell.source)
                return  # Only wholly numeric rows are applicable.
            numbers.extend(number for number, _ in quantities)
    known = [findings.read(_DATA, cell) for cell in cells]
    if any(cell is None for cell in known):
        return
    sources = tuple(cell.source for cell in cells if isinstance(cell, Read))
    if len(set(numbers)) < len(numbers):
        findings.defect(_DATA, "同行的数值检查数据不得重复", "同行检查数据存在重复值", *sources)
    else:
        findings.searched.extend(sources)


def _check_tolerance_row(findings: Findings, table: Table, row: int, serial: object, cells: tuple[CellFact, ...], originals: dict) -> bool:
    standard = table.cell(row, _STANDARD)
    result = table.cell(row, _RESULT)
    native = match_native(originals, serial, standard.raw, result.raw) if isinstance(standard, Read) and isinstance(result, Read) else None
    if native is not None:
        cells = tuple(Read(value, native.source) for value in native.values if value.strip())
    known = [fact for cell in cells if (fact := findings.read(_DATA, cell)) is not None]
    if not known:
        return False

    result_read = findings.read(_RESULT, result)
    if result_read is not None:
        if not is_strict_ok_text(result_read.raw):
            findings.defect(_RESULT, "判定结果须为 OK 或合格", f"判定结果不规范: {text(result_read.raw)}", result_read.source)
        findings.searched.append(result_read.source)

    ok = [fact for fact in known if is_strict_ok_text(fact.raw)]
    if ok:
        if others := [fact for fact in known if not is_strict_ok_text(fact.raw)]:
            findings.defect(_DATA, "定性检查数据须全为 OK 或合格", "同行混有 OK 或合格与其他检查数据", ok[0].source, *(fact.source for fact in others))
            return False
        if len(known) != len(cells):
            return False
        if _METHOD not in table.columns:
            findings.missing(_METHOD, "定性检查数据所在行缺少工具列", (table.grid.region(table.header),), DIMENSION.aliases[_METHOD])
        else:
            method = findings.read(_METHOD, table.cell(row, _METHOD))
            if method is not None:
                if not text(method.raw):
                    findings.defect(_METHOD, "定性检查数据须填写检查方法或工具", "检查数据为OK/合格但缺少检查方法", ok[0].source, method.source)
                findings.searched.append(method.source)
        findings.searched.extend(fact.source for fact in ok)
        return True

    groups = []
    for cell in known:
        quantities = measurement_quantities(cell.raw)
        if quantities is None:
            findings.defect(_DATA, "尺寸检查数据应为数值或全为 OK 或合格", f"检查数据非数值或占位符: {cell.raw}", cell.source)
        else:
            groups.append((cell, quantities))
    if not groups:
        return False

    standard_read = findings.read(_STANDARD, standard)
    if standard_read is None:
        return False
    standard_value, standard_unit = quantity_unit(text(standard_read.raw), threshold=True)
    kind, bounds = classify_quality_standard(standard_value)
    if kind == "recognized_non_range":
        findings.searched.append(standard_read.source)
        return False
    if bounds is None:
        findings.gap(_STANDARD, f"判定标准无法解析: {standard_read.raw}", standard_read.source)
        return False

    unit = findings.read("单位", table.cell(row, "单位")) if "单位" in table.columns else None
    if "单位" in table.columns and unit is None:
        return False
    row_unit = text(unit.raw).lower().replace("µ", "μ") if unit else ""
    sources = (standard_read.source, *((unit.source,) if unit else ()))
    data_sources = tuple(cell.source for cell, _ in groups)
    sample_units = {suffix for _, quantities in groups for _, suffix in quantities}
    fixed_unit = bool(standard_unit or row_unit)
    for cell, quantities in groups:
        by_unit: dict[str, list[Decimal]] = {}
        for number, suffix in quantities:
            by_unit.setdefault(suffix, []).append(number)
        for suffix, numbers in by_unit.items():
            target, issue = comparable_unit(standard_unit, row_unit, {suffix} if fixed_unit else sample_units)
            if issue:
                affected = (cell.source,) if fixed_unit else data_sources
                if issue == "incompatible":
                    findings.defect(_DATA, "检查数据须与判定标准的单位维度一致", "检查数据与判定标准的单位维度不一致", *sources, *affected)
                else:
                    reason = "数值单位无法可靠解析" if issue == "unknown" else "判定标准缺少单位，无法确认不同单位数值的比较基准"
                    findings.gap("单位", reason, *sources, *affected)
                if not fixed_unit:
                    return False
                continue
            values = (in_unit(number, suffix or row_unit, target) for number in numbers)
            measured = next((v for v in values if not bounds.accepts(str(v))), None)
            if measured is not None:
                lower, upper = "(-∞", "+∞)"
                if bounds.lower is not None:
                    lower = f"{'[' if bounds.lower_inclusive else '('}{bounds.lower}"
                if bounds.upper is not None:
                    upper = f"{bounds.upper}{']' if bounds.upper_inclusive else ')'}"
                observation = f"检查数据{measured}{target}超出公差范围{lower}, {upper}{target}，原件判定标准为{standard_read.raw}"
                if native is not None and isinstance(native.source.locator, PdfPage):
                    native_measurement_defect(findings, native.source, f"原PDF第{native.source.locator.page}页序号{compact(serial)}{observation}")
                else:
                    findings.defect(_DATA, "尺寸检查数据应在判定标准的公差范围内", observation, *sources, cell.source)
    findings.searched.extend((*sources, *data_sources))
    return True
