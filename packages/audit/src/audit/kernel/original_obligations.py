"""Interpret original and multi-file obligations. Input modules supply no executable code."""

# mypy: enable-error-code="exhaustive-match"
from __future__ import annotations

from documents.ai import AIError
from documents.model_access import ModelUnavailable
from documents.original import Original
from fitz import FileDataError

from audit import proofs as ir
from audit.clauses import CheckResult, ClauseReadError, PreparedProof, _read_gap, read_failure
from audit.contracts import GroupContextInput, UnavailableSourceError
from audit.engine.rule_engine.context import ReadAbort
from audit.kernel.table_receipts import finish_read, finish_table
from audit.tools.read import FormInputError
from audit.tools.visual import VisualFactsUnavailable


def evaluate_original(plan: ir.OriginalObligation, doc: Original, batch: GroupContextInput) -> CheckResult:
    try:
        return _evaluate(plan, doc, batch)
    except (ReadAbort, VisualFactsUnavailable, FormInputError, FileDataError, UnavailableSourceError, AIError, ModelUnavailable) as exc:
        failure = read_failure(exc)
        if failure.status == "ERR":
            raise ClauseReadError(failure.message, None, priority="P1") from exc
        return PreparedProof(_read_gap(failure.message), priority="P1")


def _evaluate(plan: ir.OriginalObligation, doc: Original, batch: GroupContextInput) -> CheckResult:
    if isinstance(plan, ir.Accreditation):
        from audit.kernel.accreditation import certificate

        return certificate(doc, batch, plan)
    if isinstance(plan, ir.MaterialSources):
        from audit.kernel.material_sources import required_mark_and_agreement

        return required_mark_and_agreement(doc, batch, plan)
    if isinstance(plan, ir.TrialApproval):
        from audit.kernel.trial_approval import trial_approval

        return trial_approval(doc, batch, plan)
    if isinstance(plan, ir.Inspection):
        from audit.kernel import inspection

        with inspection.READ(doc, batch) as report:
            match plan:
                case ir.SampleColumns():
                    proof = inspection.sample_columns(report, plan)
                case ir.ReportResults():
                    proof = inspection.report_results(report, plan)
                case ir.ReportSignatures():
                    proof = inspection.report_signatures(report, plan)
                case ir.IndexedDrawing():
                    proof = inspection.indexed_drawing(report, plan)
            return finish_table(report.tables, proof)
    if isinstance(plan, ir.MaterialListChecks):
        from audit.kernel import material_list

        with material_list.READ(doc, batch) as form:
            match plan:
                case ir.RequiredColumns():
                    proof = material_list.required_columns(form, plan)
                case ir.RequiredSignatures():
                    proof = material_list.required_signatures(form, plan)
                case ir.DrawingIdentity():
                    proof = material_list.drawing_identity(form, plan)
                case ir.ProcessTrace():
                    proof = material_list.process_trace(form, plan)
            return finish_table(form.tables, proof)
    if isinstance(plan, ir.FeatureListChecks):
        from audit.checker_lib.uaes.special_characteristics import read_feature_list
        from audit.kernel import feature_list

        with read_feature_list(doc, batch) as features:
            match plan:
                case ir.SignedHeader():
                    proof = feature_list.required_fields_and_marks(features, plan)
                case ir.FeatureRecords():
                    proof = feature_list.required_record_fields(features, plan)
                case ir.FeatureMatching():
                    proof = feature_list.reciprocal_coverage(features, plan)
            return finish_table(features.tables, proof, priority="P1")
    if isinstance(plan, ir.MeasurementSystem):
        from audit.checker_lib.uaes.msa import read_msa, read_msa_or_pages
        from audit.kernel import measurement_system as msa

        with (read_msa_or_pages if type(plan) is ir.StudyCoverage else read_msa)(doc, batch) as study:
            match plan:
                case ir.FeatureStudies():
                    proof = msa.feature_studies(study, plan)
                case ir.StudyCoverage():
                    proof = msa.study_coverage(study, plan)
                case ir.GaugeCapability():
                    proof = msa.gauge_capability(study, plan)
                case ir.PlanCoverage():
                    proof = msa.plan_coverage(study, plan)
                case ir.PlanStudy():
                    proof = msa.plan_gauges(study, plan)
                case ir.OutgoingStudy():
                    proof = msa.control_gauges(study, plan)
            return finish_read(study, proof)
    if isinstance(plan, ir.ProcessCapability):
        from audit.checker_lib.uaes.capability import read_report_tables
        from audit.kernel import process_capability as capability

        with read_report_tables(doc, batch) as tests:
            match plan:
                case ir.PerformanceLimit():
                    proof = capability.explicit_minimum_value(tests, plan)
                case ir.ProcessLimits():
                    proof = capability.minimum_count_and_value(tests, plan)
                case ir.ResultsOrPlan():
                    proof = capability.row_targets_or_plan(tests, plan)
                case ir.DirectoryCoverage():
                    proof = capability.directory_marked_records(tests, plan) if plan.records == "special" else capability.directory_and_record_coverage(tests, plan)
                case ir.DrawingCoverage():
                    proof = capability.complete_key_agreement(tests, plan)
            return finish_read(tests, proof)
    if isinstance(plan, ir.RiskAnalysis) or isinstance(plan, ir.RequiredSearch) and plan.domain == "history":
        import fitz
        from documents.files.text_rows import page_scanned

        from audit.checker_lib.uaes import fmea
        from audit.kernel import risk_analysis as risks

        # With several targets a part number can distinguish two missing documents.
        # For a single scanned target the submission inventory alone proves absence.
        directory_only = False
        if isinstance(plan, ir.PlanFeatures) and doc.path.suffix.lower() == ".pdf" and not batch.get_files_by_type(plan.document):
            if all(item.audit_id == doc.file_version_id or item.file_metadata.get("role") == "reference" for item in batch.by_audit_id.values()):
                with fitz.open(doc.path) as pdf:
                    directory_only = all(page_scanned(page) for page in pdf)
        with (fmea.NATIVE_PAGES if directory_only else fmea.TABLES)(doc, batch) as risk:
            match plan:
                case ir.RequiredSearch(criterion=criterion):
                    proof = criterion.prove(risks.require_citation_and_record(criterion, risk))
                case ir.RiskScores():
                    proof = risks.compare_row_values(risk, plan)
                case ir.PlanFeatures():
                    proof = risks.cover_by_keys(risk, plan)
                case ir.FeatureLists():
                    proof = risks.cover_by_identity_and_keys(risk, plan)
                case ir.OperationSources():
                    proof = risks.cover_by_number_and_name(risk, plan)
            return finish_read(risk, proof)
    if isinstance(plan, ir.ProcessFlow) or isinstance(plan, ir.RequiredSearch) and plan.domain == "nodes":
        from audit.checker_lib.uaes import process_flow
        from audit.kernel import process_flow as flow

        with (process_flow.NATIVE_PAGES if isinstance(plan, ir.ControlledImprint) else process_flow.TABLES)(doc, batch) as chart:
            match plan:
                case ir.RequiredSearch(criterion=criterion):
                    proof = criterion.prove(flow.cover_groups(criterion, chart))
                case ir.FeatureLegend():
                    proof = flow.require_marks_and_legend(chart, plan)
                case ir.InspectionSymbols():
                    proof = flow.compare_symbols(chart, plan)
                case ir.ControlledImprint():
                    proof = flow.require_imprint(chart, plan)
            return finish_read(chart, proof)
    from audit.checker_lib.uaes.control_plan import read_plan
    from audit.kernel import control_plan as cp

    if doc.path.suffix.lower() == ".docx":
        return PreparedProof(_read_gap("检查程序不能按本条款读取DOCX格式的原件，需人工复核。", "docx-unsupported"), priority="P1")
    rows_only = isinstance(plan, (ir.StageTrace, ir.CapabilityControl)) or (isinstance(plan, ir.RequiredSearch) and plan.domain == "resources")
    with read_plan(doc, batch, rows_only=rows_only) as control:
        match plan:
            case ir.RequiredSearch("resources", criterion):
                proof = criterion.prove(cp.process_resources(criterion, control))
            case ir.RequiredSearch("marks", criterion):
                proof = criterion.prove(cp.characteristic_marks(criterion, control))
            case ir.StageTrace():
                proof = cp.trace_stages(control, plan)
            case ir.ProductionPlan():
                proof = cp.production_plan(control, plan)
            case ir.CapabilityControl():
                proof = cp.capability_control(control, plan)
            case ir.RevisionHistory():
                proof = cp.revision_history(control, plan)
            case ir.PlanCounterparts():
                proof = cp.operation_coverage(control, plan) if plan.subject == "operations" else cp.feature_coverage(control, plan)
            case ir.OutgoingInspection():
                proof = cp.outgoing_inspections(control, plan)
            case ir.AuditTests():
                proof = cp.audit_tests(control, plan)
            case ir.SpcDimensions():
                proof = cp.spc_dimensions(control, plan)
            case ir.DrawingFeatures():
                proof = cp.drawing_feature_rows(control, plan)
            case ir.SamplingPlan():
                proof = cp.sampling_plan(control, plan)
            case ir.RequiredSearch():
                raise TypeError("unsupported_search_domain")
        return finish_read(control, proof)
