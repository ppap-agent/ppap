"""Enumerate the objects of each report domain before applying its declared predicates."""

from __future__ import annotations

from typing import TYPE_CHECKING

from audit import proofs as ir
from audit.checker_lib.report_headers import fixture_titles
from audit.clauses import CheckResult, ClauseReadError, SearchInput
from audit.kernel import (
    control_records,
    control_sheet,
    feature_register,
    feature_sheet,
    flow_records,
    inspection_sheet,
    measurement_sheet,
    numbered_reports,
    process_matrix,
    process_register,
    risk_matrix,
    risk_register,
    summary_reports,
)
from audit.kernel.fixture_report import fixture_proof
from audit.kernel.inspection_proofs import prove_inspections
from audit.kernel.measurement_proofs import prove_references, prove_series
from audit.kernel.report_seal import report_seal
from audit.proofs import SheetDomain as Domain
from audit.tools import carrier_proofs as tables

if TYPE_CHECKING:
    from documents.original import Original

    from audit.contracts import GroupContextInput
    from audit.tools.visual import OpticalReads


def observe_report(plan: ir.ObservedSearch, doc: Original, batch: GroupContextInput, rule: str, optical: OpticalReads) -> CheckResult:
    match plan:
        case ir.PhaseEvidence(criterion=criterion):
            if not criterion.matches_rule(rule):
                raise ClauseReadError("试验阶段与冻结条文不一致。", None)
            with summary_reports.phase_report(doc, batch) as report:
                return criterion.prove(summary_reports.dpvr_phase_pictures(report))
        case ir.SingleMark() as mark:
            return inspection_sheet.importance(SearchInput(doc, batch, mark, rule, optical))
        case ir.ReportSeal() as seal:
            return report_seal(SearchInput(doc, batch, seal, rule, optical))
        case ir.PhasePictures() as phases:
            return numbered_reports.phase_pictures(SearchInput(doc, batch, phases, rule, optical))
        case (ir.FixtureList() | ir.AttachmentConclusion()) as fixture:
            return fixture_proof(SearchInput(doc, batch, fixture, rule, optical))
        case ir.ManualComparison() as manual:
            return process_matrix.flow_comparison(SearchInput(doc, batch, manual, rule, optical))
        case ir.StageSelection() as stage:
            return control_records.stage(SearchInput(doc, batch, stage, rule, optical))
        case ir.PfmeaCoverage() as risks:
            return control_records.risk_coverage(SearchInput(doc, batch, risks, rule, optical))
        case ir.ListCoverage() as coverage:
            read = flow_records.list_coverage if coverage.target == "流程图" else control_records.list_coverage
            return read(SearchInput(doc, batch, coverage, rule, optical))
        case ir.FollowingStep() as step:
            return flow_records.following(SearchInput(doc, batch, step, rule, optical))


def _form(domain: Domain, each: ir.FormFields, book: tables.CarrierWorkbook):
    roles = tuple(each.fields)
    first = next(iter(each.fields.values()))
    matrix = each.customer == "理想"
    match domain:
        case Domain.INSPECTION:
            return inspection_sheet.title(book, roles, first) if isinstance(first, ir.InSetExpect) else inspection_sheet.footers(book, roles)
        case Domain.MEASUREMENTS:
            return measurement_sheet.cover(book, roles)
        case Domain.TOOLING:
            layout = summary_reports if matrix else numbered_reports
            if isinstance(first, ir.PictureColumn):
                return layout.tooling_photos(book, roles)
            if isinstance(first, ir.Signature):
                return layout.tooling_signatures(book, roles)
            return layout.tooling_header_fields(book, roles)
        case Domain.RISKS if isinstance(first, ir.HistoryDate):
            return process_matrix.pfmea_dates(book, roles) if matrix else risk_register.revisions(book, roles)
        case Domain.CONTROL:
            return process_matrix.control_headers(book, roles) if matrix else control_records.headers(book, roles)
        case Domain.RISKS | Domain.PROCESS | Domain.FEATURES if matrix:
            return process_matrix.process_headers(book, roles, domain.doc_type)
        case Domain.RISKS:
            return risk_register.headers(book, roles)
        case Domain.PROCESS:
            return flow_records.headers(book, roles)
    raise TypeError("incompatible_form_domain")


def _rows(domain: Domain, each: ir.RowCriterion, book: tables.CarrierWorkbook, rule: str, prerequisite: ir.StructuralPrerequisite | None = None) -> tables.SelectedRows:
    columns = each.columns
    matrix = each.customer == "理想"
    match domain, each:
        case Domain.MEASUREMENTS, ir.EachRow():
            return measurement_sheet._rows(book, rule, columns, prerequisite)
        case Domain.TEST_RESULTS | Domain.TEST_TYPES, ir.EachRow():
            return numbered_reports.selected_test_rows(book, rule, columns, numbered_reports.DPVR_SPEC, "N07:2" if domain is Domain.TEST_RESULTS else "N07:3")
        case Domain.TOOLING, ir.EachRow():
            return summary_reports.tooling_items(book, rule, each, prerequisite) if matrix else numbered_reports.tooling_items(book, rule, columns, prerequisite)
        case Domain.RISKS, ir.RowDimensions():
            return risk_matrix.dimensions(book, rule, columns) if matrix else risk_register.dimensions(book, rule, each)
        case Domain.RISKS, ir.RowRating():
            return risk_matrix._ratings(book, rule, columns, prerequisite) if matrix else risk_register._ratings(book, rule, columns)
        case Domain.PROCESS, ir.EachRow():
            return process_matrix.flow_content(book, rule, columns, prerequisite) if matrix else flow_records.descriptions(book, rule, columns)
        case Domain.PROCESS, ir.RowPresence():
            return flow_records._characteristics(book, rule, columns)
        case Domain.CHARACTERISTICS | Domain.METHODS | Domain.FREQUENCY, ir.RowPresence():
            return control_records.detail_rows(book, rule, columns, domain)
        case Domain.FEATURES, ir.EachRow():
            if not matrix:
                return feature_register.records(book, rule, columns)
            return feature_sheet.risk_rows(book, rule, each, prerequisite) if each.when else feature_sheet.entries(book, rule, each)
    raise TypeError("incompatible_row_domain")


def evaluate_sheet(domain: Domain, each: ir.TableCriterion, book: tables.CarrierWorkbook, rule: str, batch: GroupContextInput, prerequisite: ir.StructuralPrerequisite | None = None) -> ir.ClauseProof:
    matrix = each.customer == "理想"
    if isinstance(each, ir.FormFields):
        return tables.prove_form(book, rule, each, _form(domain, each, book))
    if isinstance(each, ir.RowCriterion):
        return tables._prove_selected_rows(book, rule, each, _rows(domain, each, book, rule, prerequisite))
    if isinstance(each, ir.OperationCoverage):
        objects = process_register.operation_tables(book, batch, rule, each)
        return ir.ClauseProof(outcomes=tuple(tables.prove_operations(book, rule, each, objects)), relation_checks=objects.relation_checks)
    if isinstance(each, ir.InspectionRows):
        return prove_inspections(book, rule, each, inspection_sheet.inspection_layout(book, rule, each, prerequisite))
    if isinstance(each, ir.RowMeasurements):
        return prove_series(book, rule, each, measurement_sheet._series(book, rule, each, prerequisite))
    if isinstance(each, ir.ColumnReferences):
        return prove_references(book, rule, each, measurement_sheet.references(book, rule, each, prerequisite))
    if isinstance(each, ir.DetailRows):
        return tables.prove_bands(book, rule, each, control_sheet._layout(book, rule, each, prerequisite))
    if isinstance(each, ir.StepMarks):
        steps = process_matrix.flow_definitions(book, rule, each.columns, connections=each.connected, prerequisite=prerequisite) if matrix else flow_records.marks(book, rule, each.columns)
        return tables.prove_steps(book, rule, each, steps)
    if isinstance(each, ir.CellSearch):
        if domain is Domain.FIXTURES:
            sheets = tuple(summary_reports.fixture_list_sheets(book)) if matrix else numbered_reports.fixture_sheets(book).lists
            cells = fixture_titles(book, sheets, prefix_at_left=not matrix)
        elif domain is Domain.FEATURES:
            cells = feature_register.titles(book, each.field)
        else:
            cells = flow_records._operations(book, each.field)
        return tables.prove_cell_search(book, rule, each, cells)
    if isinstance(each, ir.EachCriterion):
        if domain is Domain.TOOLING:
            read = (summary_reports if matrix else numbered_reports).tooling_confirmations
            return tables.prove_each(book, rule, each, tuple(read(book, rule, field, prerequisite) for field in each.subjects))
        if matrix:
            read = summary_reports.report_values
        else:
            read = numbered_reports.sample_quantities if domain is Domain.TEST_QUANTITY else numbered_reports.report_numbers
        return tables.prove_each(book, rule, each, tuple(read(book, rule, field) for field in each.subjects))
    raise TypeError("incompatible_report_layout")
