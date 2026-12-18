"""Inspection observations and coverage."""

from __future__ import annotations

from functools import partial

from audit.checker_lib.li.proof_shard_a import DIMENSION, dimension_groups, footer_value, importance_visual, match_native, native_measurements, table_grids, text
from audit.checker_lib.report_headers import absent_header
from audit.clauses import PreparedProof, SearchInput, UnreadableOriginal, quote_clause
from audit.kernel.inspection_grid import Findings, locate_label, required_label
from audit.kernel.inspection_proofs import InspectionBand, InspectionLayout
from audit.kinds import PpapDocumentType
from audit.proofs import ClauseProof, InSetExpect, InspectionRows, Met, ReadScope, ScopeDefect, SingleMark, StructuralPrerequisite, Violated
from audit.tools.audit_ir import RawFact, Read, Unread
from audit.tools.carrier_proofs import CarrierWorkbook, block_matching_scope, open_carrier_workbook
from audit.tools.visual import boolean_visual_proof

_DOC_TYPE = PpapDocumentType.DIMENSION_MEASUREMENT_REPORT

_REPORT = partial(open_carrier_workbook, doc_type=_DOC_TYPE)


_IMPORTANCE = "重要度区分"

_RESULT = "判定结果"

_DATA = "检查数据"

_ITEM = "检查项目"

_SERIAL = "序号"


def _visual_importance(query: SearchInput[SingleMark]) -> ClauseProof:
    flag = importance_visual(query.doc, query.optical)
    sources = (flag.source,) if flag is not None and flag.source is not None else ()
    value = flag.raw if isinstance(flag, Read) else None
    quote = quote_clause(query.rule, _IMPORTANCE)
    requirement = "重要度区分应恰好勾选一个选项"
    absent = "原件“重要度区分”没有勾选、勾选多个或缺少该字段"
    if value is True and sources:
        return ClauseProof(outcomes=(Met(witnesses=sources, summary="原件“重要度区分”恰好勾选一个选项"),))
    if value is False and sources:
        scope = ReadScope(total=len(sources), checked=len(sources), searched_sources=sources)
        defect = ScopeDefect(
            point_id="importance",
            requirement=requirement,
            observation=absent,
            rule_quote=quote,
            scope=scope,
            sources=sources,
        )
        return ClauseProof(outcomes=(Violated(defect=defect),))
    return boolean_visual_proof(
        point_id="importance", scope_label=_IMPORTANCE, reason="无法确认原件“重要度区分”的勾选数量。", requirement=requirement, absent_observation=absent, rule_quote=quote, sources=sources
    )


def inspection_layout(carrier: CarrierWorkbook, rule: str, each: InspectionRows, prerequisite: StructuralPrerequisite | None = None) -> InspectionLayout:
    findings = Findings(carrier, rule)
    grids, scope = table_grids(carrier, DIMENSION)
    findings.add_scope(scope)
    if not grids:
        findings.missing("主表", "未找到全功能检验报告主表", scope.searched_sources, DIMENSION.titles)
        if prerequisite and prerequisite.sheet_clause_id:
            block_matching_scope(findings.outcomes, tuple(findings.outcomes), prerequisite.sheet_clause_id)
    originals = native_measurements(carrier.doc) if each.check == "tolerance" and grids else {}
    bands = []
    owner = Findings(carrier, rule)
    for grid in grids:
        start = len(findings.outcomes)
        table = findings.require_table(grid, DIMENSION, (*each.columns, _SERIAL, _ITEM))
        if prerequisite and prerequisite.table_clause_id:
            owner_start = len(owner.outcomes)
            owner.require_table(grid, DIMENSION, prerequisite.table_columns)
            failures = findings.outcomes[start:]
            block_matching_scope(failures, owner.outcomes[owner_start:], prerequisite.table_clause_id)
            findings.outcomes[start:] = failures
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

    def native_samples(serial: object, standard: object, result: object) -> tuple[Read[str] | Unread, ...]:
        native = match_native(originals, serial, standard, result)
        return native.samples if native else ()

    return InspectionLayout(tuple(bands), tuple(findings.outcomes), tuple(findings.searched), native_samples)


def title(carrier: CarrierWorkbook, roles: tuple[str, ...], title: InSetExpect) -> dict[str, RawFact[object]]:
    grids, scope = table_grids(carrier, DIMENSION)
    if not grids:
        return absent_header(carrier, roles, scope)
    (role,) = roles
    label = locate_label(grids, role, title, above=DIMENSION, rows=20)
    fact = label[0].cell(*label[1]) if isinstance(label, tuple) else label
    return {role: carrier.translate_fact(fact)}


def importance(query: SearchInput[SingleMark]) -> ClauseProof | PreparedProof:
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
        finished = findings.finish()
        proof = finished.proof if isinstance(finished, PreparedProof) else finished
        if carrier.source_format == "pdf" and proof.status == "UNABLE":
            return _visual_importance(query)
        return finished


def footers(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[object]]:
    grids, scope = table_grids(carrier, DIMENSION)
    if not grids:
        return absent_header(carrier, roles, scope)
    facts = {}
    for role in roles:
        label = locate_label(grids, role, (role,))
        facts[role] = footer_value(*label) if isinstance(label, tuple) else carrier.translate_fact(label)
    return facts
