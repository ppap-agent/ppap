"""Declare a checker function and apply the result contract to its observations."""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, TypeVar, cast, overload

from documents.original import Original

from audit.clause_scope import ClauseScope, finalize_clause
from audit.contracts import AuditEvidence, AuditInput, AuditResultItem, DiagnosticPoint, GroupContextInput, MissingDocumentPoint, UnavailableSourceError, WrongDocumentPoint, proof_result_fields
from audit.fact_questions import BooleanFactEvaluation, FactQuestion
from audit.proofs import ClauseProof, SupplyDefect, Undetermined, UnreadGap, Violated

logger = logging.getLogger(__name__)
_ACTIVE_CLAUSE_ID: ContextVar[str | None] = ContextVar("ppap_active_clause_id", default=None)


def active_clause_id() -> str | None:
    return _ACTIVE_CLAUSE_ID.get()


def clause_rule_text(doc: Original, batch: GroupContextInput, default: str = "", *, clause_id: str | None = None) -> str:
    """Frozen rule_to_check for the active clause invocation, falling back to ``default`` in standalone calls."""
    active = _ACTIVE_CLAUSE_ID.get()
    candidates = tuple(dict.fromkeys(c for c in (active, clause_id) if c))
    rule_input = batch.rules_by_id.get(doc.file_version_id)
    if candidates and rule_input is not None:
        for target_clause in candidates:
            for row in rule_input.rules:
                if str(row.get("id") or "") == target_clause:
                    text = str(row.get("rule_to_check") or "").strip()
                    if text:
                        return text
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

    def __init__(self, reason: str, evidence: AuditEvidence | None, *, scope: ClauseScope | None = None, priority: str | None = None) -> None:
        super().__init__(reason)
        self.evidence = evidence
        self.scope = scope
        self.priority = priority


VerdictStatus = Literal["PASS", "NG", "UNABLE", "NA", "ERR"]


@dataclass(frozen=True)
class Verdict:
    status: VerdictStatus
    reason: str
    evidence: AuditEvidence | None
    scope: ClauseScope | None = None
    severity: Literal["A", "B", "C"] | None = None
    severity_reason: str | None = None
    fact_questions: tuple[FactQuestion, ...] = ()
    fact_evaluation: BooleanFactEvaluation | None = None
    priority: str | None = None
    # When known, count conclusive rule assertions, not source reads or citations.
    assertions: int | None = None
    diagnostic_points: tuple[DiagnosticPoint, ...] = ()
    diagnostic_complete: bool = False


def required_status(first: Verdict, *others: Verdict) -> VerdictStatus:
    """All checks are required. Proven defects survive open checks; an unverified check cannot pass."""
    precedence = ("NG", "ERR", "UNABLE", "NA", "PASS")
    return min((first, *others), key=lambda finding: precedence.index(finding.status)).status


def ok(reason: str, evidence: AuditEvidence | None, *, scope: ClauseScope | None = None) -> Verdict:
    return Verdict("PASS", reason, evidence, scope)


def ng(
    reason: str,
    evidence: AuditEvidence | None,
    *,
    scope: ClauseScope | None = None,
    severity: Literal["A", "B", "C"] | None = None,
    severity_reason: str | None = None,
    diagnostic_points: tuple[DiagnosticPoint, ...] = (),
    diagnostic_complete: bool = False,
) -> Verdict:
    return Verdict(
        "NG",
        reason,
        evidence,
        scope,
        severity,
        severity_reason,
        diagnostic_points=diagnostic_points,
        diagnostic_complete=diagnostic_complete,
    )


def unable(
    reason: str,
    evidence: AuditEvidence | None,
    *,
    scope: ClauseScope | None = None,
    fact_questions: tuple[FactQuestion, ...] = (),
    fact_evaluation: BooleanFactEvaluation | None = None,
    diagnostic_points: tuple[DiagnosticPoint, ...] = (),
    diagnostic_complete: bool = False,
) -> Verdict:
    return Verdict("UNABLE", reason, evidence, scope, fact_questions=fact_questions, fact_evaluation=fact_evaluation, diagnostic_points=diagnostic_points, diagnostic_complete=diagnostic_complete)


def na(reason: str, evidence: AuditEvidence | None, *, scope: ClauseScope | None = None) -> Verdict:
    return Verdict("NA", reason, evidence, scope)


def read_failure(cause: Exception, *, native: bool = False) -> Verdict:
    """Separate an unavailable original fact from a failed model or source read."""
    from documents.ai import AIError
    from documents.model_access import ModelUnavailable

    from audit.engine.rule_engine.context import GuardStop
    from audit.tools.visual import VisualFactsUnavailable

    if isinstance(cause, VisualFactsUnavailable):
        return unable(str(cause), None)
    if isinstance(cause, GuardStop):
        return Verdict(cast(Any, cause.status), cause.message, None)
    if isinstance(cause, ModelUnavailable) and cause.code in ModelUnavailable.UNGRANTED:
        return unable("当前没有可用的模型，所需原件事实尚未核实。", None)
    if isinstance(cause, ModelUnavailable) or isinstance(cause, AIError) and not native:
        return Verdict("ERR", "原件模型请求失败或结果尚未确认，尚未取得业务结论。", None)
    reason = "原件读取或检查执行失败，尚未取得业务结论。" if native else "原件读取失败，尚未取得业务结论。"
    return Verdict("ERR", reason, None)


@dataclass(frozen=True)
class PreparedProof:
    """A ClauseProof paired with format/conversion receipt metadata from the original reader."""

    proof: ClauseProof
    evidence: AuditEvidence | None = None
    priority: str | None = None


CheckResult = Verdict | ClauseProof | PreparedProof
Check = Callable[[Original, GroupContextInput], CheckResult]


@dataclass(frozen=True)
class Clause:
    identifier: str
    title: str | None
    formats: frozenset[str] | None
    check: Check

    def result(self, verdict: Verdict, *, category: str, priority: str) -> AuditResultItem:
        scope = verdict.scope
        if scope is None:
            scope = ClauseScope()
            if verdict.status in {"PASS", "NG", "NA"}:
                scope.record_execution()
        status, reason = finalize_clause(status=verdict.status, message=verdict.reason, ctx=scope)
        if status == "PASS" and not (verdict.evidence and verdict.evidence.sources):
            status, reason = "UNABLE", "未取得可追溯的原件事实，不能判为通过。"
        if status in {"PASS", "NA"} and verdict.fact_questions:
            status, reason = "UNABLE", "原件事实尚未核实，需人工复核。"
        empty = scope.empty_scope()
        empty_basis = None
        if empty and status == empty[0] and not scope.has_scanned_row() and (scope.execution_count == 0 or scope.finished_scans_yielded_nothing()):
            empty_basis = empty[1]
        # A conversion or coverage guard can downgrade an inner decision. Do not project its unproved violations.
        points = tuple(point for point in verdict.diagnostic_points if status == "NG" or status in {"UNABLE", "ERR"} and point.kind in {"blocked_by", "unread", "rule_underspecified"})
        return AuditResultItem(
            clause_id=self.identifier,
            classification=category,
            item=self.title or category,
            priority=verdict.priority or priority,
            status=status,
            suggestions=reason,
            evidence=verdict.evidence,
            diagnostic_points=points if status == verdict.status else (),
            diagnostic_complete=verdict.diagnostic_complete and status == verdict.status and points == verdict.diagnostic_points,
            checks_performed=None if verdict.scope is None and verdict.evidence is None and verdict.status in {"UNABLE", "ERR"} else scope.execution_count,
            assertions_performed=verdict.assertions,
            empty_scope_basis=empty_basis,
            scope=scope.finished_scan_scope(),
            clarifications=[{**question, "clause_id": self.identifier} for question in scope.questions()],
            severity=verdict.severity,
            severity_reason=verdict.severity_reason,
            fact_questions=list(verdict.fact_questions),
            fact_evaluation=verdict.fact_evaluation,
        )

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
        outcomes = tuple(
            Violated(defect=outcome.defect.model_copy(update={"checked_versions": checked_versions}))
            if isinstance(outcome, Violated) and isinstance(outcome.defect, SupplyDefect) and not outcome.defect.checked_versions
            else outcome
            for outcome in proof.outcomes
        )
        proof = proof.model_copy(update={"outcomes": outcomes})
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
        if batch is None:
            batch = GroupContextInput()
        if doc.file_version_id not in batch.by_audit_id:
            item = AuditInput(audit_id=doc.file_version_id, file_url=str(doc.path))
            batch = batch.model_copy(update={"by_audit_id": {**batch.by_audit_id, item.audit_id: item}})
        checked_versions = tuple(sorted(batch.by_audit_id))
        if self.formats is not None and doc.path.suffix.lower() not in self.formats:
            gap = UnreadGap(point_id="unsupported-format", scope_label="原件格式", reason="该检查程序尚不支持此条款或原件格式")
            return self._proof_result(ClauseProof(outcomes=(Undetermined(gap=gap),)), doc=doc, category=category, priority=priority, checked_versions=checked_versions)
        token = _ACTIVE_CLAUSE_ID.set(self.identifier)
        try:
            with rendering_original(doc):
                verdict = self.check(doc, batch)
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
            )
        except ClauseReadError as exc:
            verdict = Verdict("ERR", str(exc), exc.evidence, scope=exc.scope, priority=exc.priority)
        finally:
            _ACTIVE_CLAUSE_ID.reset(token)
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
        verdict = replace(
            verdict,
            diagnostic_points=tuple(
                point.model_copy(update={"checked_versions": checked_versions}) if isinstance(point, (MissingDocumentPoint, WrongDocumentPoint)) else point for point in verdict.diagnostic_points
            ),
        )
        return self.result(verdict, category=category, priority=priority)


_F = TypeVar("_F")
Finish = Callable[[Any], CheckResult]


@overload
def clause(identifier: str, *, title: str | None = None, formats: frozenset[str] | None = None) -> Callable[[Check], Clause]: ...


@overload
def clause(
    identifier: str, *, title: str | None = None, formats: frozenset[str] | None = None, read: Callable[[Original, GroupContextInput], AbstractContextManager[tuple[_F, Finish] | CheckResult]]
) -> Callable[[Callable[[_F], CheckResult]], Clause]: ...


def clause(identifier: str, *, title: str | None = None, formats: frozenset[str] | None = None, read=None):
    """Name a decision. A reader owns the facts and evidence, or returns an early source availability result."""

    def declare(check):
        if read is None:
            return Clause(identifier, title, formats, check)

        def check_original(doc: Original, batch: GroupContextInput) -> CheckResult:
            from documents.ai import AIError
            from documents.model_access import ModelUnavailable
            from fitz import FileDataError

            from audit.engine.rule_engine.context import GuardStop
            from audit.tools.read import FormInputError
            from audit.tools.visual import VisualFactsUnavailable

            with read(doc, batch) as reading:
                if isinstance(reading, (Verdict, ClauseProof, PreparedProof)):
                    return reading
                facts, finish = reading
                try:
                    decision = check(facts)
                except (GuardStop, VisualFactsUnavailable, FormInputError, FileDataError, UnavailableSourceError, AIError, ModelUnavailable) as exc:
                    decision = read_failure(exc)
                    if decision.status == "ERR":
                        logger.error("Clause %s: %s", identifier, type(exc).__name__)
                except Exception as exc:
                    # Keep executor classification and redact exception text, which can include original data.
                    logger.error("Clause %s: %s", identifier, type(exc).__name__)
                    raise
                return finish(decision)

        return Clause(identifier, title, formats, check_original)

    return declare


def rebind_clause(clause_obj: Clause, identifier: str) -> Clause:
    """Bind an existing declared Clause under an explicit alias ID in controlled fixture suites."""
    return replace(clause_obj, identifier=identifier)
