"""Compile static declarations and evaluate their obligations against frozen inputs."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Generic, Literal, TypeVar, assert_never, overload

from documents.model_access import ModelUnavailable
from documents.original import Original

from audit.clause_execution import ClauseExecution, FrozenObservations, active_clause
from audit.contracts import AuditEvidence, AuditInput, AuditResultItem, ExecutionDiagnostic, GroupContextInput, UnavailableSourceError, proof_result_fields
from audit.engine.rule_engine.context import ReadAbort, unable
from audit.engine.rule_engine.contracts import Decision
from audit.models import Artifact, EvidenceSource, PdfPage
from audit.presets import preset_clause_text, preset_rule
from audit.proofs import (
    ApprovalRoute,
    BoundForm,
    BoundObligation,
    BoundReport,
    BoundsCriterion,
    ClauseProof,
    DeclaredObligation,
    DeliveryRecord,
    DrawingCoverage,
    FeatureMatching,
    FieldCriterion,
    FileFormat,
    FormColumns,
    GaugeCapability,
    ImageReading,
    Inspection,
    Met,
    ObservedSearch,
    OrderSignatures,
    OriginalObligation,
    PackagingContent,
    PerformanceLimit,
    ProcessLimits,
    ReadFailure,
    RelationCheckpoint,
    RequiredSearch,
    ResultsOrPlan,
    RiskScores,
    SignedForm,
    Standalone,
    StructuralPrerequisite,
    Submission,
    SupplyDefect,
    TableCriterion,
    TableHeader,
    TableSearch,
    TextReading,
    TraceableAreas,
    Undetermined,
    UnreadGap,
    UnsupportedCarrier,
    Violated,
    Warrant,
    declared_fields,
)
from audit.tools.text import TextReadError
from audit.tools.unread_regions import aggregate_unread_gaps

if TYPE_CHECKING:
    from audit.proofs import ReportBinding
    from audit.tools.signatures import FormLayout
    from audit.tools.visual import OpticalReads


def clause_rule_text(doc: Original, batch: GroupContextInput, *, clause_id: str, customer: str) -> str:
    """Only a standalone check without frozen rules can use its packaged text."""
    if not batch.rules_by_id:
        return preset_clause_text(customer, clause_id)
    rule_input = batch.rules_by_id.get(doc.file_version_id)
    if rule_input is not None:
        for row in rule_input.rules:
            if row.get("id") == clause_id and (text := str(row.get("rule_to_check") or "").strip()):
                return text
    raise ClauseReadError(f"本轮冻结条文缺少 {clause_id} 的审核内容", None)


def quote_clause(rule_text: str, *preferred: str) -> str:
    """Return a verbatim non-empty substring of ``rule_text`` whenever ``rule_text`` is non-empty."""
    for candidate in preferred:
        token = candidate.strip()
        if token and token in rule_text:
            return token
    stripped = rule_text.strip()
    if stripped:
        return stripped
    for candidate in preferred:
        if token := candidate.strip():
            return token
    return "条款要求"


class UnreadableOriginal(RuntimeError):
    """The reader could not open an original. No check count is available yet."""

    def __init__(self, reason: str, evidence: AuditEvidence | None) -> None:
        super().__init__(reason)
        self.evidence = evidence


class ClauseReadError(RuntimeError):
    """A technical failure with the observations already made by this clause."""

    def __init__(self, reason: str, evidence: AuditEvidence | None, *, checks_performed: int | None = None, priority: str | None = None) -> None:
        super().__init__(reason)
        self.evidence = evidence
        self.checks_performed = checks_performed if checks_performed is not None else int(bool(evidence and evidence.sources))
        self.priority = priority


def read_failure(cause: Exception, *, native: bool = False) -> ReadAbort:
    """Separate an unavailable original fact from a failed model or source read."""
    from documents.ai import AIError

    from audit.tools.visual import VisualFactsUnavailable

    if isinstance(cause, VisualFactsUnavailable):
        return unable(str(cause))
    if isinstance(cause, ReadAbort):
        return cause
    if isinstance(cause, ModelUnavailable) and cause.code in ModelUnavailable.UNGRANTED:
        return unable("当前没有可用的模型，所需原件事实尚未核实。")
    if isinstance(cause, ModelUnavailable) or isinstance(cause, AIError) and not native:
        return ReadAbort(Decision.ERR, "原件模型请求失败或结果尚未确认，尚未取得业务结论。")
    reason = "原件读取或检查执行失败，尚未取得业务结论。" if native else "原件读取失败，尚未取得业务结论。"
    return ReadAbort(Decision.ERR, reason)


def _read_gap(reason: str, point_id: str = "read-unavailable", label: str = "原件读取", *, failure: ReadFailure | None = None) -> ClauseProof:
    return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id=point_id, scope_label=label, reason=reason, failure=failure)),))


@dataclass(frozen=True)
class PreparedProof:
    """A ClauseProof paired with format/conversion receipt metadata from the original reader."""

    proof: ClauseProof
    evidence: AuditEvidence | None = None
    priority: str | None = None


CheckResult = ClauseProof | PreparedProof

_Search = TypeVar("_Search", bound=ObservedSearch)


@dataclass(frozen=True)
class SearchInput(Generic[_Search]):
    doc: Original
    batch: GroupContextInput
    obligation: _Search
    rule: str
    optical: OpticalReads


def _with_observations(result: CheckResult, run: ClauseExecution) -> CheckResult:
    proof = result.proof if isinstance(result, PreparedProof) else result
    proof = proof.model_copy(update={"text_readings": tuple(run.text_readings), "image_readings": tuple(run.image_readings), "table_headers": tuple(run.table_headers)})
    return replace(result, proof=proof) if isinstance(result, PreparedProof) else proof


def _bind_supply(proof: ClauseProof, checked_versions: tuple[str, ...]) -> ClauseProof:
    outcomes = tuple(
        Violated(defect=outcome.defect.model_copy(update={"checked_versions": checked_versions}))
        if isinstance(outcome, Violated) and isinstance(outcome.defect, SupplyDefect) and not outcome.defect.checked_versions
        else outcome
        for outcome in proof.outcomes
    )
    return proof.model_copy(update={"outcomes": outcomes})


def _target_batch(doc: Original, batch: GroupContextInput | None) -> GroupContextInput:
    if batch is None:
        batch = GroupContextInput()
    if doc.file_version_id in batch.by_audit_id:
        return batch
    item = AuditInput(audit_id=doc.file_version_id, file_url=str(doc.path))
    return batch.model_copy(update={"by_audit_id": {**batch.by_audit_id, item.audit_id: item}})


@dataclass(frozen=True)
class Clause:
    identifier: str
    title: str | None
    formats: frozenset[str] | None
    obligations: DeclaredObligation

    def __post_init__(self) -> None:
        if not isinstance(self.obligations, DeclaredObligation):
            raise TypeError("invalid_clause_obligation")
        if isinstance(self.obligations, Warrant):
            entry, _, number = self.identifier.partition(":")
            if number != str(self.obligations.requirement.value) or preset_rule(self.customer, entry).source_type != "T17":
                raise ValueError("warrant_clause_mismatch")

    @property
    def customer(self) -> str:
        plan = self.obligations
        if isinstance(plan, BoundReport):
            return plan.criterion.customer
        return plan.customer if isinstance(plan, (Warrant, ObservedSearch)) else "UAES"

    @property
    def field_criteria(self) -> Mapping[str, FieldCriterion] | None:
        return declared_fields(self.obligations)

    def criteria_at(self, audit_at: datetime, suffix: str | None = None) -> BoundObligation:
        """Bind time-dependent predicates to the round, including during host verification."""
        if suffix is not None and self.formats is not None and suffix.lower() not in self.formats:
            return UnsupportedCarrier(self.formats)
        if isinstance(self.obligations, BoundReport):
            return self.obligations.at(audit_at)
        return self.obligations

    def __call__(self, source: Original | Path, batch: GroupContextInput | None = None, *, category: str = "规则审核", priority: str = "P0") -> AuditResultItem:
        """Check one original. A standalone file needs no audit task or platform setup."""

        doc = Original(source.name, source) if isinstance(source, Path) else source
        batch = _target_batch(doc, batch)
        checked_versions = tuple(sorted(batch.by_audit_id))
        try:
            plan = self.criteria_at(batch.audit_at, doc.path.suffix)
            rule = "" if isinstance(plan, UnsupportedCarrier) else clause_rule_text(doc, batch, clause_id=self.identifier, customer=self.customer)
            verdict = evaluate(plan, doc, batch, rule, self.identifier)
        except UnreadableOriginal as exc:
            return AuditResultItem(
                clause_id=self.identifier,
                classification=category,
                item=self.title or category,
                priority=priority,
                status="ERR",
                suggestions=f"{self.identifier} {exc}",
                evidence=exc.evidence,
                checks_performed=None,
                diagnostic_points=(ExecutionDiagnostic(kind="execution_failed", point_id="execution"),),
            )
        except ClauseReadError as failure:
            return AuditResultItem(
                clause_id=self.identifier,
                classification=category,
                item=self.title or category,
                priority=failure.priority or priority,
                status="ERR",
                suggestions=str(failure),
                evidence=failure.evidence,
                checks_performed=failure.checks_performed,
                diagnostic_points=(ExecutionDiagnostic(kind="execution_failed", point_id="execution"),),
            )
        prepared = verdict if isinstance(verdict, PreparedProof) else PreparedProof(verdict)
        proof = _bind_supply(prepared.proof, checked_versions)
        fields = proof_result_fields(proof, source_format=doc.path.suffix.lower().lstrip("."), clause_id=self.identifier, prepared=prepared.evidence)
        return AuditResultItem(clause_id=self.identifier, classification=category, item=self.title or category, priority=prepared.priority or priority, **fields)


def evaluate(plan: BoundObligation, doc: Original, batch: GroupContextInput, rule: str, identifier: str, observed: FrozenObservations | None = None, *, inspect_gaps: bool = False) -> CheckResult:
    """Both execution and verification interpret the same immutable plan."""
    from audit.tools.visual import rendering_original

    run = ClauseExecution(
        identifier,
        set(),
        doc.file_version_id,
        observed,
        inspect_gaps=inspect_gaps,
        collect_images=not isinstance(plan, (FileFormat, Warrant, ObservedSearch)),
        table_search=plan if isinstance(plan, TableSearch) else None,
    )
    token = active_clause.set(run)
    try:
        with run.resources, rendering_original(doc):
            try:
                result = _derive(plan, doc, batch, rule)
            except ReadAbort as exc:
                if any(reading.failure for reading in run.text_readings) or any(reading.failure for reading in run.image_readings):
                    failure = exc.problem if isinstance(exc, TextReadError) else None
                    return _with_observations(_read_gap(exc.message, failure=failure), run)
                if exc.failed:
                    raise ClauseReadError(exc.message, None) from exc
                # Stopping a read cannot establish that a supplier omitted a document.
                return _read_gap(exc.message)
            except UnavailableSourceError:
                return _read_gap("checker_reference_unavailable", "reference-unavailable", "关联原件")
            except ModelUnavailable as exc:
                if exc.code not in ModelUnavailable.UNGRANTED:
                    raise ClauseReadError(read_failure(exc).message, None) from exc
                return _read_gap("model_unavailable", "model-unavailable", "模型服务")
            if run.text_readings or run.image_readings or run.table_headers:
                result = _with_observations(result, run)
            if isinstance(result, PreparedProof):
                proof = aggregate_unread_gaps(result.proof)
                if proof is not result.proof:
                    evidence = result.evidence
                    if evidence is not None:
                        prior = set(result.proof.cited_sources())
                        sources = tuple(dict.fromkeys((*proof.cited_sources(), *(source for source in evidence.sources if source not in prior))))
                        evidence = evidence.model_copy(update={"sources": sources})
                    result = replace(result, proof=proof, evidence=evidence)
            else:
                result = aggregate_unread_gaps(result)
            if run.checkpoints is not None:
                proof = result.proof if isinstance(result, PreparedProof) else result
                fields = declared_fields(plan) or {}
                if any(
                    point.left_role in fields if isinstance(point, RelationCheckpoint) else point.field in fields or isinstance(point.expect, BoundsCriterion)
                    for point in run.checkpoints.symmetric_difference(proof.evaluated_checkpoints())
                ):
                    raise ClauseReadError("条款证明中的检查点与本次执行的检查点不一致。", None)
            return result
    finally:
        active_clause.reset(token)


def check_rule_binding(plan: BoundObligation, rule: str) -> None:
    """Check declared rule dependencies before reading any file, also for clauses without samples."""
    if isinstance(plan, (BoundForm, RequiredSearch)):
        matches = plan.criterion.matches_rule(rule)
    elif isinstance(plan, (PackagingContent, TraceableAreas, OrderSignatures, GaugeCapability)):
        matches = plan.matches_rule(rule)
    elif isinstance(plan, FeatureMatching):
        from audit.checker_lib.uaes.feature_list_rules import matches_coverage

        matches = matches_coverage(rule, plan)
    elif isinstance(plan, RiskScores):
        from audit.checker_lib.uaes.risk_analysis_rules import matches_scores

        matches = matches_scores(rule, plan)
    elif isinstance(plan, Inspection):
        from audit.checker_lib.uaes.inspection_rules import matches_inspection

        matches = matches_inspection(rule, plan)
    elif isinstance(plan, (ProcessLimits, PerformanceLimit, ResultsOrPlan)):
        from audit.checker_lib.uaes.process_capability_rules import matches_limits

        matches = matches_limits(rule, plan)
    elif isinstance(plan, FileFormat):
        matches = all(role.rule_quote in rule for role in (plan.incomplete, plan.unsupported))
    else:
        return
    if not matches:
        raise ClauseReadError("已登记的审核范围或判准与冻结条文不一致。", None)


def _derive(plan: BoundObligation, doc: Original, batch: GroupContextInput, rule: str) -> CheckResult:
    from audit.tools.carrier_proofs import evaluate_table

    check_rule_binding(plan, rule)
    if isinstance(plan, UnsupportedCarrier):
        if doc.path.suffix.lower() in plan.formats:
            raise ClauseReadError("已支持的原件格式不能跳过审核。", None)
        return _read_gap("该检查程序尚不支持此条款或原件格式", "unsupported-format", "原件格式")
    if isinstance(plan, BoundReport):
        return evaluate_table(plan, doc, rule, batch)
    item = batch.by_audit_id[doc.file_version_id]
    if isinstance(plan, OriginalObligation):
        from audit.kernel.original_obligations import evaluate_original

        return evaluate_original(plan, doc, batch)
    if isinstance(plan, Submission):
        from audit.kernel.submission import prove_submission

        return prove_submission(plan, doc, batch, rule)
    if isinstance(plan, ApprovalRoute):
        from audit.kernel.approval import prove_approval

        return prove_approval(doc, batch, rule, plan)
    if isinstance(plan, (FormColumns, DeliveryRecord)):
        from audit.kernel.history_proofs import prove_history

        return prove_history(doc, batch, rule, plan)
    if isinstance(plan, (PackagingContent, TraceableAreas)):
        from audit.kernel.section_proofs import prove_packaging, prove_trace

        return prove_packaging(doc, batch, plan) if isinstance(plan, PackagingContent) else prove_trace(doc, batch, plan)
    if isinstance(plan, (Warrant, ObservedSearch)):
        from audit.kernel.report_domains import observe_report
        from audit.kernel.warrant import prove_warrant
        from audit.tools.visual import OpticalReads

        run = active_clause.get()
        supplied = run.supplied if run else None
        optical = OpticalReads(doc.file_version_id, supplied.optical_fields if supplied else None)
        result = prove_warrant(plan, doc, batch, rule, optical) if isinstance(plan, Warrant) else observe_report(plan, doc, batch, rule, optical)
        proof = result.proof if isinstance(result, PreparedProof) else result
        proof = proof.model_copy(update={"optical_fields": tuple(optical.used)})
        return replace(result, proof=proof) if isinstance(result, PreparedProof) else proof
    if isinstance(plan, FileFormat):
        from audit.tools.batch import original_name
        from audit.tools.binary import read_header
        from audit.tools.read import original_evidence

        header = read_header(doc)
        return PreparedProof(plan.prove(header, original_name(item)), original_evidence(header.suffix, (header.source,)))
    from audit.kernel.signatures import prove_form_signatures, prove_signatures

    if isinstance(plan, BoundForm):
        return prove_form_signatures(doc, item, plan.criterion, plan.layout)
    if isinstance(plan, OrderSignatures):
        from audit.checker_lib.uaes.order_spec import read_signatures

        return prove_signatures(doc, plan, read_signatures(doc, item))
    assert_never(plan)


def _unread_points(proof: ClauseProof) -> set[str]:
    return {point.point_id for point in proof.proof_points() if isinstance(point, UnreadGap)}


def inspection_kind(plan: BoundObligation, baseline: ClauseProof, filename: str | Path) -> Literal["table", "visual"] | None:
    """Offer only views the bound layout can acquire from this original."""
    from audit.proofs import ControlledImprint, FeatureStudies, InspectionSymbols, RequiredSearch, ResultsOrPlan, SingleMark
    from audit.tools.carrier_proofs import DetailTableLayout

    if baseline.status == "ERR" or baseline.fact_questions or baseline.fact_evaluation is not None:
        return None
    suffix = Path(filename).suffix.lower()
    if isinstance(plan, DrawingCoverage):
        # The table belongs to a companion drawing, not necessarily to the report.
        return "table"
    if isinstance(plan, BoundReport) and isinstance(plan.layout, DetailTableLayout):
        return "table" if suffix in {".xlsx", ".xlsm", ".xls"} else None
    if isinstance(plan, RiskScores) and suffix == ".pdf":
        return "visual"
    if not _unread_points(baseline):
        return None
    if isinstance(plan, (ControlledImprint, InspectionSymbols, SingleMark)):
        return "visual" if suffix == ".pdf" else None
    if isinstance(plan, ResultsOrPlan):
        return "visual" if suffix in {".xlsx", ".xlsm"} else None
    if isinstance(plan, FeatureStudies) or isinstance(plan, RequiredSearch) and plan.domain in {"nodes", "history"}:
        return "visual"
    return None


def survey_delta(baseline: ClauseProof, proof: ClauseProof) -> tuple[TableHeader | ImageReading | TextReading, ...]:
    """A review can append observations, never replace the original readings."""
    extra: list[TableHeader | ImageReading | TextReading] = []
    for prior, current in ((baseline.table_headers, proof.table_headers), (baseline.image_readings, proof.image_readings), (baseline.text_readings, proof.text_readings)):
        if current[: len(prior)] != prior:
            return ()
        extra.extend(current[len(prior) :])
    return tuple(extra) if proof.optical_fields == baseline.optical_fields else ()


class PanelReview(Artifact):
    """Unlisted cells on a partially inspected panel are the inspected ones. A whole missing panel needs no cell list."""

    file_version_id: str
    page: int
    table: int | None
    total: int | None
    recorded: bool = False
    checked: int = 0
    unclear: int = 0
    missing: tuple[tuple[int, int], ...] = ()
    failure: ReadFailure | None = None

    @property
    def complete(self) -> bool:
        return self.failure is None and self.total == self.checked


def scan_survey_scope(baseline: ClauseProof, additions: tuple[ImageReading, ...], *, original: Original | None = None) -> tuple[PanelReview, ...]:
    """Reconcile the verified frames in original order, including panels with no legible headings."""
    from audit.tools.scan_transcription import GridRemainder, GridSurvey, ScanPair

    replies = iter(r for r in additions if r.operation == GridSurvey.__name__)
    remainders: dict[tuple[EvidenceSource, ...], list[ImageReading]] = {}
    for reading in additions:
        if reading.operation == GridRemainder.__name__:
            remainders.setdefault(reading.frames, []).append(reading)
    panels = []
    for page in (*baseline.image_readings, *additions):
        if page.operation != "scanned_table":
            continue
        site = page.frames[0]
        if not isinstance(site.locator, PdfPage):
            raise ValueError("unbound_scan_page")
        version, number = site.file_version_id, site.locator.page
        if not page.facts or not (grids := ScanPair.model_validate(page.facts).grids):
            panels.append(PanelReview(file_version_id=version, page=number, table=None, total=None, failure=page.failure))
            continue
        for index, grid in enumerate(grids, start=1):
            response = next(replies, None)
            wanted = {(row + 1, col + 1) for row, col, *_ in grid.spans}
            addressed = GridSurvey.model_validate(response.facts).addressed(wanted) if response and not response.failure else {}
            failure = response.failure if response else None
            if response:
                extra = remainders.pop(response.frames, [])
                parts = GridRemainder.requests(wanted - addressed.keys(), failure)
                if len(extra) > len(parts):
                    raise ValueError("unbound_scan_panel")
                for keys, part in zip(parts, extra):
                    if part.facts:
                        addressed.update(GridRemainder.model_validate(part.facts).addressed(keys))
                if parts and len(parts) == len(extra):
                    failure = next((part.failure for part in extra if part.failure), None if addressed.keys() == wanted else failure)
            panels.append(
                PanelReview(
                    file_version_id=version,
                    page=number,
                    table=index,
                    total=len(wanted),
                    recorded=response is not None,
                    checked=len(addressed),
                    unclear=sum(value is None for value in addressed.values()),
                    missing=tuple(sorted(wanted - addressed.keys())) if addressed else (),
                    failure=failure,
                )
            )
    if next(replies, None) is not None or remainders:
        raise ValueError("unbound_scan_panel")
    if original is not None:
        from documents.files.text_rows import scanned_pages

        seen = {panel.page for panel in panels if panel.file_version_id == original.file_version_id}
        for number in scanned_pages(original.path):
            if number not in seen:
                panels.append(PanelReview(file_version_id=original.file_version_id, page=number, table=None, total=None, failure=ReadFailure.NOT_STARTED))
    return tuple(panels)


def inspect_original(
    plan: BoundObligation,
    doc: Original,
    batch: GroupContextInput,
    rule: str,
    baseline: ClauseProof,
    additions: tuple[ImageReading | TableHeader | TextReading, ...] | None = None,
) -> ClauseProof | None:
    """Acquire extra views in Deep, or re-derive from the exact guest delta without model access."""
    kind = inspection_kind(plan, baseline, doc.path)
    if not kind:
        return None
    headers = tuple(v for v in additions or () if isinstance(v, TableHeader))
    images = tuple(v for v in additions or () if isinstance(v, ImageReading))
    texts = tuple(v for v in additions or () if isinstance(v, TextReading))
    if isinstance(plan, RiskScores):
        from audit.engine.runtime import get_runtime
        from audit.tools.scan_transcription import GridSurvey, scan_observations

        # With no initial inventory, start at the original. Never replace
        # existing scan receipts or resend a call with an uncertain outcome.
        fresh = not baseline.image_readings and not baseline.execution_gap
        if additions is None and fresh:
            prepare = getattr(get_runtime(), "readable_pdf", None)
            if not callable(prepare):
                return None
            images = tuple(scan_observations(prepare(doc.path)[1], doc.file_version_id))
            if not images:
                return None
        elif additions is not None and (not images or images[0].operation != ("scanned_table" if fresh else GridSurvey.__name__)):
            return None
    observed = FrozenObservations(baseline.text_readings + texts, baseline.image_readings + images, baseline.optical_fields, baseline.table_headers + headers)
    result = evaluate(plan, doc, _target_batch(doc, batch), rule, "", observed, inspect_gaps=additions is None)
    proof = result.proof if isinstance(result, PreparedProof) else result
    delta = survey_delta(baseline, proof)
    if proof.status == "ERR" or not delta or additions is not None and delta != additions:
        return None
    # A panel survey re-evaluates every addressed cell. One disputed
    # reading must not discard the other panels or their execution gaps.
    if kind == "visual" and not isinstance(plan, RiskScores):
        old = {out.defect.point_id: out.defect for out in baseline.outcomes if isinstance(out, Violated)}
        new = {out.defect.point_id: out.defect for out in proof.outcomes if isinstance(out, Violated)}
        if (old.keys() - new.keys()) & _unread_points(proof):
            return None
        if old == new and proof.status == baseline.status and _unread_points(baseline) == _unread_points(proof):
            if additions is None:
                readings = tuple(entry for entry in delta if isinstance(entry, (ImageReading, TextReading)))
                if any(entry.failure for entry in readings):
                    from audit.tools.survey import InterruptedSurvey

                    raise InterruptedSurvey(readings)
            return None
    return _bind_supply(proof, tuple(sorted(batch.by_audit_id)))


def verify_plan(plan: BoundObligation, doc: Original, batch: GroupContextInput, rule: str, proof: ClauseProof) -> ClauseProof | None:
    """Rebuild a finding from frozen observations without granting another model call."""
    batch = _target_batch(doc, batch)
    observed = FrozenObservations(proof.text_readings, proof.image_readings, proof.optical_fields, proof.table_headers)
    try:
        result = evaluate(plan, doc, batch, rule, "", observed)
    except (ClauseReadError, UnreadableOriginal):
        return None
    expected = result.proof if isinstance(result, PreparedProof) else result
    expected = _bind_supply(expected, tuple(sorted(batch.by_audit_id)))
    if expected.model_dump() == proof.model_dump():
        return expected
    # Deep submits a corrected witness first, without the generated summaries.
    # Preserve every occurrence and never accept replacement display text.
    if expected.model_dump(exclude={"outcomes"}) != proof.model_dump(exclude={"outcomes"}):
        return None
    points = (point.model_copy(update={"summary": ""}) if isinstance(point, Met) else point for point in expected.outcomes)
    return expected if Counter(points) == Counter(proof.outcomes) else None


@overload
def clause(identifier: str, *, title: str | None = None, formats: frozenset[str] | None = None, obligations: Standalone) -> Callable[[Callable[[], None]], Clause]: ...


@overload
def clause(identifier: str, *, title: str | None = None, formats: frozenset[str] | None = None, obligations: SignedForm) -> Callable[[Callable[[], FormLayout]], Clause]: ...


@overload
def clause(
    identifier: str, *, title: str | None = None, formats: frozenset[str] | None = None, obligations: TableCriterion, prerequisite: StructuralPrerequisite | None = None
) -> Callable[[Callable[[], ReportBinding]], Clause]: ...


def clause(
    identifier: str,
    *,
    title: str | None = None,
    formats: frozenset[str] | None = None,
    obligations: Standalone | SignedForm | TableCriterion,
    prerequisite: StructuralPrerequisite | None = None,
) -> Callable[[Callable[[], ReportBinding | FormLayout | None]], Clause]:
    """Compile before opening any original. A declaration never receives a document or a verdict."""

    if prerequisite is not None and not isinstance(obligations, TableCriterion):
        raise TypeError(f"{identifier}: prerequisite_requires_table_criterion")

    def declare(describe: Callable[[], ReportBinding | FormLayout | None]) -> Clause:
        from audit.tools.signatures import FormLayout

        layout = describe()
        plan: DeclaredObligation
        if isinstance(obligations, Standalone) and layout is None:
            plan = obligations
        elif isinstance(obligations, SignedForm) and type(layout) is FormLayout:
            plan = BoundForm(obligations, layout)
        elif isinstance(obligations, TableCriterion) and layout is not None and not isinstance(layout, FormLayout):
            plan = BoundReport(obligations, layout, prerequisite)
        else:
            raise TypeError(f"{identifier}: unsupported_obligation")
        return Clause(identifier, title, formats, plan)

    return declare
