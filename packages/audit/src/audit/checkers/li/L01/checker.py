"""Li Auto full-functional inspection report."""

import re
from collections.abc import Iterator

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
    importance_visual,
    match_native,
    measurement_cells,
    native_measurement_defect,
    native_measurements,
    open_report,
    present,
    required_label,
    rule_text,
    table_grids,
    text,
)
from audit.clauses import PreparedProof, UnreadableOriginal, clause, quote_clause
from audit.contracts import GroupContextInput
from audit.engine.checkers.dimension_measurement_policy import check_duplicates, check_qualitative_method, check_tolerance, is_strict_ok_text, split_tokens
from audit.kinds import PpapDocumentType
from audit.models import PdfPage
from audit.proofs import ClauseProof, Met, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated
from audit.tools.audit_ir import Read
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, issue_proof
from documents.original import Original

_DOC_TYPE = PpapDocumentType.DIMENSION_MEASUREMENT_REPORT
_TITLE = "全功能检验报告"
_IMPORTANCE = "重要度区分"
_METHOD = "供方检查方法/检查工具"
_STANDARD = "判定标准"
_RESULT = "判定结果"
_DATA = "检查数据"
_ITEM = "检查项目"
_SERIAL = "序号"
_REJECTED_METHODS = {"/", "-", "—", "－", "na", "n/a", "none", "null", "／", "ok", "合格", "pass", "正确"}


@clause("L01:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check_form(doc, batch, 1)


@clause("L01:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    try:
        return _check_form(doc, batch, 2)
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


@clause("L01:6", formats=STANDARD_TABLE_FORMATS)
def clause_6(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check_rows(doc, batch, 6)


@clause("L01:7", formats=STANDARD_TABLE_FORMATS)
def clause_7(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check_rows(doc, batch, 7)


@clause("L01:8", formats=STANDARD_TABLE_FORMATS)
def clause_8(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check_form(doc, batch, 8)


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


def _check_form(doc: Original, batch: GroupContextInput, number: int) -> ClauseProof | PreparedProof:
    rule = rule_text(doc, batch, f"L01:{number}")
    with open_report(doc, doc_type=_DOC_TYPE) as carrier:
        if carrier.issue:
            if number == 2:
                return _visual_importance(doc, rule)
            return issue_proof(carrier, rule_text=rule, requirement="原件应有可读的全功能检验报告")
        findings = Findings(carrier, rule)
        candidates, scope = table_grids(carrier, DIMENSION)
        findings.add_scope(scope)
        if not candidates:
            findings.missing("主表", "未找到全功能检验报告主表", scope.searched_sources, DIMENSION.titles)
        elif number == 1:
            required_label(findings, candidates, "报告标题", (_TITLE,), rows=20, cols=20)
        elif number == 2:
            marked = required_label(findings, candidates, _IMPORTANCE, (_IMPORTANCE,), rows=40, cols=30)
            if marked is not None:
                grid, label = marked
                marks = findings.read(_IMPORTANCE, grid.form_value(label, direction="right", width=12))
                if marks is not None and sum(text(marks.raw).count(mark) for mark in IMPORTANCE_CHECKS) != 1:
                    findings.defect(_IMPORTANCE, "重要度区分应恰好勾选一个选项", f"重要度标记不规范（“{marks.raw}”）", marks.source)
        else:
            for role in DIMENSION_FOOTER:
                found = required_label(findings, candidates, role, (role,), rows=400, cols=40)
                if found is not None:
                    grid, label = found
                    value = grid.form_value(label, direction="right", width=8, stop_labels=tuple(name for name in DIMENSION_FOOTER if name != role))
                    findings.nonempty(role, value, TEXT_BLANKS)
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
        7: (_DATA, _RESULT, _METHOD),
    }[number]
    with open_report(doc, doc_type=_DOC_TYPE) as carrier:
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
                reads = tuple(findings.read(_DATA, cell) for cell in cells)
                known = tuple(fact for fact in reads if fact is not None)
                values = tuple(fact.raw for fact in known)
                if number == 6:
                    checked = True
                    for fact in known:
                        if not is_strict_ok_text(fact.raw):
                            findings.defect(_DATA, "非尺寸检查数据只应填写 OK 或合格", f"非尺寸数据不合规: {fact.raw}", fact.source)
                    continue
                if len(known) != len(cells):
                    continue
                if number == 3:
                    checked |= _check_tolerance_row(findings, table, row, serial, known, originals)
                elif number == 5:
                    decision = check_duplicates(values)
                    if decision.status == "NG":
                        findings.defect(_DATA, "同行的数值检查数据不得重复", decision.reason, *(fact.source for fact in known))
                elif number == 7:
                    method = findings.read(_METHOD, table.cell(row, _METHOD))
                    if method is not None:
                        decision = check_qualitative_method(values, method.raw)
                        if decision.status == "NG":
                            findings.defect(_METHOD, "尺寸检查数据全为 OK 或合格时应使用通止规、菲林尺或卡板", decision.reason, method.source, *(fact.source for fact in known))
        if not checked and not findings.outcomes and number in {3, 4, 6}:
            observation = {3: "未识别到可校验的尺寸区检查数据", 4: "未找到供方检查方法/检查工具列的可检查内容", 6: "未识别到非尺寸区域数据"}[number]
            findings.defect(_DATA, "至少应有一条可检查的记录", observation, *findings.searched)
        return findings.finish()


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


def _check_tolerance_row(findings: Findings, table: Table, row: int, serial: object, cells: tuple[Read, ...], originals: dict) -> bool:
    standard = findings.read(_STANDARD, table.cell(row, _STANDARD))
    result = findings.read(_RESULT, table.cell(row, _RESULT))
    method = findings.read(_METHOD, table.cell(row, _METHOD)) if _METHOD in table.columns else None
    unit = findings.read("单位", table.cell(row, "单位")) if "单位" in table.columns else None
    if standard is None or result is None or (_METHOD in table.columns and method is None) or ("单位" in table.columns and unit is None):
        return False
    native = match_native(originals, serial, standard.raw, result.raw)
    values = native.values if native is not None else tuple(cell.raw for cell in cells)
    decision = check_tolerance(standard.raw, values, result.raw, method.raw if method else "", unit=text(unit.raw) if unit else "")
    sources = (standard.source, result.source, *(cell.source for cell in cells), *((method.source,) if method else ()), *((unit.source,) if unit else ()))
    if decision.status == "NG":
        if native is not None and isinstance(native.source.locator, PdfPage):
            native_measurement_defect(findings, native.source, f"原PDF第{native.source.locator.page}页序号{compact(serial)}{decision.reason}")
        else:
            findings.defect(_DATA, "尺寸检查数据及判定结果应符合判定标准", decision.reason, *sources)
    elif decision.status == "UNABLE":
        findings.gap(_DATA, decision.reason, *sources)
    return decision.status == "PASS"
