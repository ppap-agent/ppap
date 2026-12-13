"""Li Auto full-functional inspection report."""

from functools import partial

from audit.checker_lib.li.proof_shard_a import (
    DIMENSION,
    DIMENSION_FOOTER,
    IMPORTANCE_CHECKS,
    Findings,
    dimension_groups,
    footer_value,
    importance_visual,
    locate_label,
    match_native,
    native_measurements,
    required_label,
    table_grids,
    text,
)
from audit.checker_lib.report_headers import absent_header, required
from audit.clauses import PreparedProof, SearchInput, UnreadableOriginal, clause, quote_clause
from audit.engine.checkers.dimension_measurement_policy import (
    STRICT_OK,
)
from audit.kinds import PpapDocumentType
from audit.proofs import ClauseProof, ExplicitMethod, FormFields, InSetExpect, InspectionRows, Met, QualitativeTools, ReadScope, ScopeDefect, SingleMark, Undetermined, UnreadGap, Violated
from audit.tools.audit_ir import RawFact, Read
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, open_carrier_workbook
from audit.tools.inspection_proofs import InspectionBand, InspectionLayout

_DOC_TYPE = PpapDocumentType.DIMENSION_MEASUREMENT_REPORT
_REPORT = partial(open_carrier_workbook, doc_type=_DOC_TYPE)
_TITLE = InSetExpect(allowed=("全功能检验报告",))
_IMPORTANCE = "重要度区分"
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


@clause("L01:2", formats=STANDARD_TABLE_FORMATS, obligations=SingleMark("理想", _IMPORTANCE, IMPORTANCE_CHECKS))
def clause_2(query: SearchInput[SingleMark]) -> ClauseProof | PreparedProof:
    from contextlib import ExitStack

    from audit.tools.carrier_proofs import issue_proof

    with ExitStack() as stack:
        try:
            carrier = stack.enter_context(_REPORT(query.doc))
        except UnreadableOriginal:
            if query.doc.path.suffix.lower() != ".pdf":
                raise
            return _visual_importance(query)
        rule = query.rule
        if carrier.issue:
            if carrier.source_format == "pdf":
                return _visual_importance(query)
            return issue_proof(carrier, rule_text=rule, requirement=query.obligation.label)
        findings = Findings(carrier, rule)
        candidates, scope = table_grids(carrier, DIMENSION)
        findings.add_scope(scope)
        if not candidates:
            findings.missing("主表", "未找到全功能检验报告主表", scope.searched_sources, DIMENSION.titles)
        else:
            marked = required_label(
                findings,
                candidates,
                query.obligation.label,
                (query.obligation.label,),
            )
            if marked is not None:
                grid, label = marked
                marks = findings.read(query.obligation.label, grid.right_value(label, width=grid.sheet.max_column))
                if marks is not None and not query.obligation.accepts(text(marks.raw)):
                    findings.defect(query.obligation.label, "重要度区分应恰好勾选一个选项", f"重要度标记不规范（“{marks.raw}”）", marks.source)
        return findings.finish()


@clause("L01:3", formats=STANDARD_TABLE_FORMATS, read=_REPORT, obligations=InspectionRows("理想", "tolerance"))
def clause_3(carrier: CarrierWorkbook, rule: str, each: InspectionRows) -> InspectionLayout:
    return inspection_layout(carrier, rule, each)


@clause("L01:4", formats=STANDARD_TABLE_FORMATS, read=_REPORT, obligations=InspectionRows("理想", ExplicitMethod(frozenset(_REJECTED_METHODS))))
def clause_4(carrier: CarrierWorkbook, rule: str, each: InspectionRows) -> InspectionLayout:
    return inspection_layout(carrier, rule, each)


@clause("L01:5", formats=STANDARD_TABLE_FORMATS, read=_REPORT, obligations=InspectionRows("理想", "distinct"))
def clause_5(carrier: CarrierWorkbook, rule: str, each: InspectionRows) -> InspectionLayout:
    return inspection_layout(carrier, rule, each)


@clause("L01:6", formats=STANDARD_TABLE_FORMATS, read=_REPORT, obligations=InspectionRows("理想", STRICT_OK))
def clause_6(carrier: CarrierWorkbook, rule: str, each: InspectionRows) -> InspectionLayout:
    return inspection_layout(carrier, rule, each)


@clause("L01:7", formats=STANDARD_TABLE_FORMATS, read=_REPORT, obligations=InspectionRows("理想", QualitativeTools(("通止规", "菲林尺", "卡板"))))
def clause_7(carrier: CarrierWorkbook, rule: str, each: InspectionRows) -> InspectionLayout:
    return inspection_layout(carrier, rule, each)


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


def _visual_importance(query: SearchInput[SingleMark]) -> ClauseProof:
    flag = importance_visual(query.doc, query.optical)
    sources = (flag.source,) if flag is not None else ()
    value = flag.raw if flag is not None else None
    rule = query.rule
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


def inspection_layout(carrier: CarrierWorkbook, rule: str, each: InspectionRows) -> InspectionLayout:
    findings = Findings(carrier, rule)
    grids, scope = table_grids(carrier, DIMENSION)
    findings.add_scope(scope)
    if not grids:
        findings.missing("主表", "未找到全功能检验报告主表", scope.searched_sources, DIMENSION.titles)
    originals = native_measurements(carrier.doc) if each.check == "tolerance" and grids else {}
    bands = []
    for grid in grids:
        table = findings.require_table(grid, DIMENSION, (*each.columns, _SERIAL, _ITEM))
        if table is None:
            continue
        if each.section and table.columns[_DATA][1] >= table.columns[_RESULT][1]:
            findings.defect(_DATA, "检查数据列应位于判定结果列左侧", "检查数据列与判定结果列的顺序不正确", grid.region(table.header))
            continue
        markers = dict(dimension_groups(table))
        if each.section and not markers:
            findings.defect("尺寸分区", "检验报告应标出尺寸或非尺寸分区", "未识别到逻辑分区标记", grid.region(table.header))
            continue
        bands.append(InspectionBand(grid.sheet, table.header, {role: col for role, (_, col) in table.columns.items()}, markers))

    def native_samples(serial: object, standard: object, result: object) -> tuple[Read[str], ...]:
        native = match_native(originals, serial, standard, result)
        return native.samples if native else ()

    return InspectionLayout(tuple(bands), tuple(findings.outcomes), tuple(findings.searched), native_samples)
