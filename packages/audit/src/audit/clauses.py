"""Declare a checker function and apply the proof-carrying result contract to its observations."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Generic, TypeVar, overload

from documents.original import Original

from audit.clause_execution import ClauseExecution, FrozenObservations, active_clause
from audit.contracts import AuditEvidence, AuditInput, AuditResultItem, ExecutionDiagnostic, GroupContextInput, UnavailableSourceError, proof_result_fields
from audit.engine.rule_engine.context import ReadAbort, unable
from audit.engine.rule_engine.contracts import Decision
from audit.presets import preset_clause_text
from audit.proofs import (
    AuditTests,
    BoundEach,
    BoundsCriterion,
    BoundSearch,
    CellSearch,
    ClauseCriteria,
    ClauseProof,
    ColumnReferences,
    ConditionalCriterion,
    DeadlineCriterion,
    DeliveryRecord,
    DetailRows,
    DiagramPage,
    EachCriterion,
    FactCriterion,
    FieldCriterion,
    FileFormat,
    FilledGrid,
    FormFields,
    IndexedDrawing,
    InspectionRows,
    KeyedColumn,
    ListCoverage,
    ObservedSearch,
    OperationCoverage,
    OpticalField,
    OutgoingInspection,
    PlanCounterparts,
    RelationCheckpoint,
    RelationCriterion,
    ReportLimits,
    RiskScores,
    RowCriterion,
    RowMeasurements,
    ScalarCriterion,
    SearchCriterion,
    SearchFacts,
    StepMarks,
    StudyCoverage,
    SupplyDefect,
    TableCriterion,
    TriggeredColumn,
    Undetermined,
    UnreadGap,
    Violated,
)

if TYPE_CHECKING:
    from audit.tools.audit_ir import MissingSlot
    from audit.tools.binary import FileHeader
    from audit.tools.carrier_proofs import (
        CarrierWorkbook,
        CellValues,
        ColumnLayout,
        DetailLayout,
        FormColumn,
        FormValue,
        SelectedFields,
        SelectedOperations,
        SelectedRows,
        SelectedSheets,
        SelectedSteps,
    )
    from audit.tools.inspection_proofs import InspectionLayout
    from audit.tools.measurement_proofs import SelectedReferences, SelectedSeries
    from audit.tools.visual import OpticalReads

logger = logging.getLogger(__name__)


def clause_rule_text(doc: Original, batch: GroupContextInput, default: str = "", *, clause_id: str | None = None, customer: str | None = None) -> str:
    """Read the active clause in this round. A standalone checker can use its packaged preset."""
    run = active_clause.get()
    active = run.identifier if run is not None else clause_id
    if active and batch.rules_by_id:
        rule_input = batch.rules_by_id.get(doc.file_version_id)
        rows = rule_input.rules if rule_input is not None else ()
        for row in rows:
            if row.get("id") == active and (text := str(row.get("rule_to_check") or "").strip()):
                return text
        raise ClauseReadError(f"本轮冻结条文缺少 {active} 的审核内容", None)
    if customer and (preset_id := clause_id or active):
        return preset_clause_text(customer, preset_id)
    return default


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
    from documents.model_access import ModelUnavailable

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


def _read_gap(reason: str, point_id: str = "read-unavailable") -> ClauseProof:
    return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id=point_id, scope_label="原件读取", reason=reason)),))


@dataclass(frozen=True)
class PreparedProof:
    """A ClauseProof paired with format/conversion receipt metadata from the original reader."""

    proof: ClauseProof
    evidence: AuditEvidence | None = None
    priority: str | None = None


CheckResult = ClauseProof | PreparedProof
Check = Callable[[Original, GroupContextInput], CheckResult]

_Search = TypeVar("_Search", bound=ObservedSearch)


@dataclass(frozen=True)
class SearchInput(Generic[_Search]):
    doc: Original
    batch: GroupContextInput
    obligation: _Search
    rule: str
    optical: OpticalReads


def _bind_criterion(value: ScalarCriterion | RelationCriterion, audit_at: datetime) -> ScalarCriterion | RelationCriterion:
    if isinstance(value, ConditionalCriterion) and isinstance(value.criterion, DeadlineCriterion):
        return replace(value, criterion=value.criterion.bind(audit_at))
    return value.bind(audit_at) if isinstance(value, DeadlineCriterion) else value


def _with_observations(result: CheckResult, run: ClauseExecution) -> CheckResult:
    proof = result.proof if isinstance(result, PreparedProof) else result
    proof = proof.model_copy(update={"text_readings": tuple(run.text_readings), "image_readings": tuple(run.image_readings)})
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
    check: Check
    field_criteria: Mapping[str, FieldCriterion] | None = None
    obligations: BoundSearch | BoundEach | FileFormat | None = None

    def criteria_at(self, audit_at: datetime) -> ClauseCriteria | None:
        """Resolve execution-time operands from the same clock the host gives the checker."""
        if isinstance(self.obligations, BoundEach):
            return self.obligations.at(audit_at)
        if self.obligations is not None:
            return self.obligations
        if self.field_criteria is None:
            return None
        return {field: tuple(_bind_criterion(item, audit_at) for item in value) if isinstance(value, tuple) else _bind_criterion(value, audit_at) for field, value in self.field_criteria.items()}

    def _proof_result(
        self,
        proof: ClauseProof,
        *,
        doc: Original,
        category: str,
        priority: str,
        checked_versions: tuple[str, ...],
        prepared_evidence: AuditEvidence | None = None,
    ) -> AuditResultItem:
        proof = _bind_supply(proof, checked_versions)
        fields = proof_result_fields(proof, source_format=doc.path.suffix.lower().lstrip("."), clause_id=self.identifier)
        if prepared_evidence is not None:
            fields["evidence"] = {
                **fields["evidence"],
                "required": prepared_evidence.required,
                "source_format": prepared_evidence.source_format,
                "prepared_format": prepared_evidence.prepared_format,
                "conversion_strategies": prepared_evidence.conversion_strategies,
                "diagnostics": prepared_evidence.diagnostics,
            }
        return AuditResultItem.model_validate(
            {
                "clause_id": self.identifier,
                "classification": category,
                "item": self.title or category,
                "priority": priority,
                **fields,
            }
        )

    def __call__(self, source: Original | Path, batch: GroupContextInput | None = None, *, category: str = "规则审核", priority: str = "P0") -> AuditResultItem:
        """Check one original. A standalone file needs no audit task or platform setup."""
        from audit.tools.visual import rendering_original

        doc = Original(source.name, source) if isinstance(source, Path) else source
        batch = _target_batch(doc, batch)
        checked_versions = tuple(sorted(batch.by_audit_id))
        if self.formats is not None and doc.path.suffix.lower() not in self.formats:
            gap = UnreadGap(point_id="unsupported-format", scope_label="原件格式", reason="该检查程序尚不支持此条款或原件格式")
            return self._proof_result(ClauseProof(outcomes=(Undetermined(gap=gap),)), doc=doc, category=category, priority=priority, checked_versions=checked_versions)
        run = ClauseExecution(
            self.identifier,
            set() if self.field_criteria is not None else None,
            doc.file_version_id,
            collect_images=isinstance(self.obligations, BoundSearch) and isinstance(self.obligations.criterion, FactCriterion),
        )
        token = active_clause.set(run)
        try:
            with rendering_original(doc):
                verdict = self.check(doc, batch)
                if (run.text_readings or run.image_readings) and isinstance(self.obligations, BoundSearch):
                    verdict = _with_observations(verdict, run)
                if run.checkpoints is not None:
                    proof = verdict.proof if isinstance(verdict, PreparedProof) else verdict
                    if isinstance(proof, ClauseProof):
                        fields = self.field_criteria or {}
                        if any(
                            point.left_role in fields if isinstance(point, RelationCheckpoint) else point.field in fields or isinstance(point.expect, BoundsCriterion)
                            for point in run.checkpoints.symmetric_difference(proof.evaluated_checkpoints())
                        ):
                            raise ClauseReadError("条款证明中的检查点与本次执行的检查点不一致。", None)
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
        except (ClauseReadError, ReadAbort) as exc:
            if isinstance(exc, ReadAbort):
                if exc.status != "ERR":
                    # A read can stop on any reference. Only the clause can prove a supplier defect.
                    return self._proof_result(_read_gap(exc.message), doc=doc, category=category, priority=priority, checked_versions=checked_versions)
                failure = ClauseReadError(exc.message, None)
            else:
                failure = exc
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
        finally:
            active_clause.reset(token)
        if isinstance(verdict, PreparedProof):
            return self._proof_result(
                verdict.proof,
                doc=doc,
                category=category,
                priority=verdict.priority or priority,
                checked_versions=checked_versions,
                prepared_evidence=verdict.evidence,
            )
        if isinstance(verdict, ClauseProof):
            return self._proof_result(verdict, doc=doc, category=category, priority=priority, checked_versions=checked_versions)
        return AuditResultItem(
            clause_id=self.identifier,
            classification=category,
            item=self.title or category,
            priority=priority,
            status="ERR",
            suggestions="检查程序未产出可核验的条款证明。",
            checks_performed=None,
            diagnostic_points=(ExecutionDiagnostic(kind="execution_failed", point_id="execution"),),
        )


_F = TypeVar("_F")
_Obligation = TypeVar("_Obligation", bound=FactCriterion)
Finish = Callable[[Any], CheckResult]


@overload
def clause(
    identifier: str, *, title: str | None = None, formats: frozenset[str], obligations: _Obligation
) -> Callable[[Callable[[Original, GroupContextInput, _Obligation], CheckResult]], Clause]: ...


@overload
def clause(
    identifier: str,
    *,
    title: str | None = None,
    formats: frozenset[str],
    obligations: _Obligation,
    read: Callable[[Original, GroupContextInput], AbstractContextManager[tuple[_F, Finish] | CheckResult]],
    on_unread: Callable[[_F, str], ClauseProof] | None = None,
) -> Callable[[Callable[[_F, _Obligation], CheckResult]], Clause]: ...


@overload
def clause(identifier: str, *, title: str | None = None, formats: frozenset[str], obligations: _Search) -> Callable[[Callable[[SearchInput[_Search]], CheckResult]], Clause]: ...


@overload
def clause(
    identifier: str,
    *,
    formats: frozenset[str],
    obligations: StepMarks,
    read: Callable[[Original], AbstractContextManager[CarrierWorkbook]],
) -> Callable[[Callable[[CarrierWorkbook, str, tuple[str, ...]], SelectedSteps]], Clause]: ...


@overload
def clause(
    identifier: str,
    *,
    formats: frozenset[str],
    obligations: ColumnReferences,
    read: Callable[[Original], AbstractContextManager[CarrierWorkbook]],
) -> Callable[[Callable[[CarrierWorkbook, str, ColumnReferences], SelectedReferences]], Clause]: ...


@overload
def clause(
    identifier: str,
    *,
    formats: frozenset[str],
    obligations: InspectionRows,
    read: Callable[[Original], AbstractContextManager[CarrierWorkbook]],
) -> Callable[[Callable[[CarrierWorkbook, str, InspectionRows], InspectionLayout]], Clause]: ...


@overload
def clause(
    identifier: str,
    *,
    formats: frozenset[str],
    obligations: RowMeasurements,
    read: Callable[[Original], AbstractContextManager[CarrierWorkbook]],
) -> Callable[[Callable[[CarrierWorkbook, str, RowMeasurements], SelectedSeries]], Clause]: ...


@overload
def clause(
    identifier: str,
    *,
    title: str | None = None,
    obligations: FileFormat,
) -> Callable[[Callable[[FileHeader], AuditEvidence]], Clause]: ...


@overload
def clause(
    identifier: str,
    *,
    title: str | None = None,
    formats: frozenset[str] | None = None,
    obligations: CellSearch,
    read: Callable[[Original], AbstractContextManager[CarrierWorkbook]],
) -> Callable[[Callable[[CarrierWorkbook, str], CellValues]], Clause]: ...


@overload
def clause(
    identifier: str,
    *,
    title: str | None = None,
    formats: frozenset[str] | None = None,
    obligations: TriggeredColumn,
    read: Callable[[Original], AbstractContextManager[CarrierWorkbook]],
) -> Callable[[Callable[[CarrierWorkbook, tuple[str, ...]], FormColumn | MissingSlot]], Clause]: ...


@overload
def clause(
    identifier: str,
    *,
    title: str | None = None,
    formats: frozenset[str] | None = None,
    obligations: FormFields,
    read: Callable[[Original], AbstractContextManager[CarrierWorkbook]],
) -> Callable[[Callable[[CarrierWorkbook, tuple[str, ...]], Mapping[str, FormValue]]], Clause]: ...


@overload
def clause(
    identifier: str,
    *,
    title: str | None = None,
    formats: frozenset[str] | None = None,
    obligations: FilledGrid,
    read: Callable[[Original], AbstractContextManager[CarrierWorkbook]],
) -> Callable[[Callable[[CarrierWorkbook, str], SelectedSheets]], Clause]: ...


@overload
def clause(identifier: str, *, title: str | None = None, formats: frozenset[str] | None = None, field_criteria: Mapping[str, FieldCriterion] | None = None) -> Callable[[Check], Clause]: ...


@overload
def clause(
    identifier: str,
    *,
    title: str | None = None,
    formats: frozenset[str] | None = None,
    field_criteria: Mapping[str, FieldCriterion] | None = None,
    read: Callable[[Original, GroupContextInput], AbstractContextManager[tuple[_F, Finish] | CheckResult]],
) -> Callable[[Callable[[_F], CheckResult]], Clause]: ...


@overload
def clause(
    identifier: str,
    *,
    title: str | None = None,
    formats: frozenset[str] | None = None,
    obligations: OperationCoverage,
    read: Callable[[Original], AbstractContextManager[CarrierWorkbook]],
) -> Callable[[Callable[[CarrierWorkbook, GroupContextInput, str, OperationCoverage], SelectedOperations]], Clause]: ...


@overload
def clause(
    identifier: str,
    *,
    title: str | None = None,
    formats: frozenset[str] | None = None,
    obligations: SearchCriterion,
    read: Callable[[Original, GroupContextInput], AbstractContextManager[tuple[_F, Finish] | PreparedProof]],
) -> Callable[[Callable[[_F, tuple[DiagramPage, ...] | None], SearchFacts]], Clause]: ...


@overload
def clause(
    identifier: str,
    *,
    title: str | None = None,
    formats: frozenset[str] | None = None,
    obligations: DetailRows,
    read: Callable[[Original], AbstractContextManager[CarrierWorkbook]],
) -> Callable[[Callable[[CarrierWorkbook, str, DetailRows], DetailLayout]], Clause]: ...


@overload
def clause(
    identifier: str,
    *,
    title: str | None = None,
    formats: frozenset[str] | None = None,
    obligations: KeyedColumn,
    read: Callable[[Original], AbstractContextManager[CarrierWorkbook]],
) -> Callable[[Callable[[], ColumnLayout]], Clause]: ...


@overload
def clause(
    identifier: str,
    *,
    title: str | None = None,
    formats: frozenset[str] | None = None,
    obligations: EachCriterion,
    read: Callable[[Original], AbstractContextManager[CarrierWorkbook]],
) -> Callable[[Callable[[CarrierWorkbook, str, str], SelectedFields]], Clause]: ...


@overload
def clause(
    identifier: str,
    *,
    title: str | None = None,
    formats: frozenset[str] | None = None,
    obligations: RowCriterion,
    read: Callable[[Original], AbstractContextManager[CarrierWorkbook]],
) -> Callable[[Callable[[CarrierWorkbook, str, tuple[str, ...]], SelectedRows]], Clause]: ...


def clause(
    identifier: str,
    *,
    title: str | None = None,
    formats: frozenset[str] | None = None,
    field_criteria: Mapping[str, FieldCriterion] | None = None,
    obligations: SearchCriterion | OperationCoverage | TableCriterion | FileFormat | ObservedSearch | FactCriterion | None = None,
    read=None,
    on_unread=None,
):
    """Name a decision. A reader owns the facts and evidence, or returns an early source availability result."""

    if obligations is not None and (field_criteria is not None or not isinstance(obligations, FactCriterion) and (read is None) != isinstance(obligations, (FileFormat, ObservedSearch))):
        raise ValueError("ambiguous_clause_criteria")
    if isinstance(obligations, (ReportLimits, StudyCoverage)):
        field_criteria = obligations.fields
    elif isinstance(obligations, (ListCoverage, IndexedDrawing)) and obligations.comparison is not None:
        field_criteria = {obligations.comparison.left_role: obligations.comparison}
    elif isinstance(obligations, RiskScores):
        field_criteria = {f"初始{letter}": obligations.bounds for letter in obligations.roles.values()}
    elif isinstance(obligations, PlanCounterparts):
        field_criteria = {obligations.identity[0].left_role: obligations.identity}
    elif isinstance(obligations, (OutgoingInspection, AuditTests)):
        field_criteria = {obligations.identity.left_role: obligations.identity}
    elif isinstance(obligations, DeliveryRecord):
        field_criteria = {field: ConditionalCriterion(obligations.required, obligations.condition) for field in obligations.columns}
    declared = MappingProxyType(dict(field_criteria)) if field_criteria is not None else None

    def declare(check):
        if isinstance(obligations, FileFormat):
            from audit.tools.batch import original_name
            from audit.tools.binary import read_header

            def check_header(doc: Original, batch: GroupContextInput) -> PreparedProof:
                header = read_header(doc)
                name = original_name(batch.by_audit_id[doc.file_version_id])
                return PreparedProof(obligations.prove(header, name), check(header))

            return Clause(identifier, title, formats, check_header, obligations=obligations)
        if read is None and obligations is None:
            return Clause(identifier, title, formats, check, declared)

        if isinstance(obligations, TableCriterion):
            from audit.tools.carrier_proofs import finish_carrier, prove_cell_search, prove_column, prove_details, prove_each, prove_form, prove_grid, prove_rows, prove_steps, prove_trigger

            def derive(carrier: CarrierWorkbook, rule: str, each: TableCriterion) -> ClauseProof:
                if isinstance(each, DetailRows):
                    return prove_details(carrier, rule, each, check)
                if isinstance(each, KeyedColumn):
                    return prove_column(carrier, rule, each, check())
                if isinstance(each, InspectionRows):
                    from audit.tools.inspection_proofs import prove_inspections

                    return prove_inspections(carrier, rule, each, check)
                if isinstance(each, (RowMeasurements, ColumnReferences)):
                    from audit.tools.measurement_proofs import prove_references, prove_series

                    if isinstance(each, ColumnReferences):
                        return prove_references(carrier, rule, each, check)
                    return prove_series(carrier, rule, each, check)
                if isinstance(each, StepMarks):
                    return prove_steps(carrier, rule, each, check)
                if isinstance(each, CellSearch):
                    return prove_cell_search(carrier, rule, each, check)
                if isinstance(each, TriggeredColumn):
                    return prove_trigger(carrier, rule, each, check)
                if isinstance(each, FormFields):
                    return prove_form(carrier, rule, each, check)
                if isinstance(each, FilledGrid):
                    return prove_grid(carrier, rule, each, check)
                if isinstance(each, RowCriterion):
                    return prove_rows(carrier, rule, each, check)
                return prove_each(carrier, rule, each, check)

            def evaluate(doc: Original, rule: str, each: TableCriterion) -> CheckResult:
                with read(doc) as carrier:
                    proof = derive(carrier, rule, each)
                    return finish_carrier(carrier, proof.outcomes, target_checks=proof.target_checks, scope=proof.scope, notes=proof.notes)

            def reselect(doc: Original, rule: str, each: TableCriterion) -> ClauseProof:
                result = evaluate(doc, rule, each)
                return result.proof if isinstance(result, PreparedProof) else result

            bound = BoundEach(obligations, reselect)

            def check_table(doc: Original, batch: GroupContextInput) -> CheckResult:
                each = bound.at(batch.audit_at).criterion
                rule = clause_rule_text(doc, batch, customer=each.customer, clause_id=identifier)
                return evaluate(doc, rule, each)

            return Clause(identifier, title, formats, check_table, obligations.declarations(), bound)

        search = obligations

        def check_original(doc: Original, batch: GroupContextInput, pages: tuple[DiagramPage, ...] | None = None, optical: tuple[OpticalField, ...] | None = None) -> CheckResult:
            from documents.ai import AIError
            from documents.model_access import ModelUnavailable
            from fitz import FileDataError

            from audit.tools.read import FormInputError
            from audit.tools.visual import VisualFactsUnavailable

            if read is None and isinstance(search, FactCriterion):
                return check(doc, batch, search)
            if isinstance(search, ObservedSearch):
                from audit.tools.visual import OpticalReads

                rule = clause_rule_text(doc, batch, customer=search.customer, clause_id=identifier)
                readings = OpticalReads(doc.file_version_id, optical)
                result = check(SearchInput(doc, batch, search, rule, readings))
                proof = result.proof if isinstance(result, PreparedProof) else result
                proof = proof.model_copy(update={"optical_fields": tuple(readings.used)})
                return replace(result, proof=proof) if isinstance(result, PreparedProof) else proof
            if isinstance(search, OperationCoverage):
                from audit.tools.carrier_proofs import finish_carrier, issue_proof, prove_operations

                rule = clause_rule_text(doc, batch, customer=search.customer, clause_id=identifier)
                with read(doc) as carrier:
                    if carrier.issue:
                        return issue_proof(carrier, rule_text=rule, requirement=f"核对{search.target}和过程流程图")
                    selected = check(carrier, batch, rule, search)
                    return finish_carrier(carrier, prove_operations(carrier, rule, search, selected))
            with read(doc, batch) as reading:
                if isinstance(reading, (ClauseProof, PreparedProof)):
                    return reading
                facts, finish = reading
                try:
                    if isinstance(search, FactCriterion):
                        decision = check(facts, search)
                    elif isinstance(search, SearchCriterion):
                        decision = search.prove(check(facts, pages))
                    else:
                        decision = check(facts)
                except (ReadAbort, VisualFactsUnavailable, FormInputError, FileDataError, UnavailableSourceError, AIError, ModelUnavailable) as exc:
                    failure = read_failure(exc)
                    if failure.status == "ERR":
                        logger.error("Clause %s: %s", identifier, type(exc).__name__)
                        finished = finish(_read_gap(failure.message, "read-error"))
                        ev = finished.evidence if isinstance(finished, PreparedProof) else None
                        prio = finished.priority if isinstance(finished, PreparedProof) else None
                        raise ClauseReadError(failure.message, ev, priority=prio) from None
                    decision = on_unread(facts, failure.message) if on_unread else _read_gap(failure.message)
                except Exception as exc:
                    # Keep executor classification and redact exception text, which can include original data.
                    logger.error("Clause %s: %s", identifier, type(exc).__name__)
                    raise
                return finish(decision)

        def reselect_search(doc: Original, batch: GroupContextInput, proposed: ClauseProof) -> ClauseProof | None:
            from audit.tools.visual import rendering_original

            if formats is not None and doc.path.suffix.lower() not in formats:
                return None
            batch = _target_batch(doc, batch)
            run = ClauseExecution(identifier, None, doc.file_version_id, FrozenObservations(proposed.text_readings, proposed.image_readings), collect_images=isinstance(search, FactCriterion))
            token = active_clause.set(run)
            try:
                with run.resources, rendering_original(doc):
                    result = check_original(doc, batch, proposed.diagram_pages, proposed.optical_fields)
                if run.text_readings or run.image_readings:
                    result = _with_observations(result, run)
                proof = result.proof if isinstance(result, PreparedProof) else result
                return _bind_supply(proof, tuple(sorted(batch.by_audit_id)))
            except (ClauseReadError, UnreadableOriginal, ReadAbort, UnavailableSourceError):
                return None
            finally:
                active_clause.reset(token)

        return Clause(identifier, title, formats, check_original, declared, BoundSearch(search, reselect_search, declared) if search else None)

    return declare


def rebind_clause(clause_obj: Clause, identifier: str) -> Clause:
    """Bind an existing declared Clause under an explicit alias ID in controlled fixture suites."""
    return replace(clause_obj, identifier=identifier)
