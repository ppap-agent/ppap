"""Declare a checker function and apply the proof-carrying result contract to its observations."""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, TypeVar, cast, overload

from documents.original import Original

from audit.clause_scope import ClauseScope
from audit.contracts import AuditEvidence, AuditInput, AuditResultItem, EvidenceSource, ExecutionDiagnostic, GroupContextInput, UnavailableSourceError, proof_result_fields
from audit.fact_questions import BooleanFactEvaluation, FactQuestion
from audit.models import FileSpan
from audit.proofs import ClauseProof, ReadScope, ScopeDefect, SupplyDefect, Undetermined, UnreadGap, Violated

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
    """Internal three-valued reader observation tuple consumed inside UAES sub-readers."""

    status: VerdictStatus
    reason: str
    evidence: AuditEvidence | None
    scope: ClauseScope | None = None
    severity: Literal["A", "B", "C"] | None = None
    severity_reason: str | None = None
    fact_questions: tuple[FactQuestion, ...] = ()
    fact_evaluation: BooleanFactEvaluation | None = None
    priority: str | None = None


def ok(reason: str, evidence: AuditEvidence | None, *, scope: ClauseScope | None = None) -> Verdict:
    return Verdict("PASS", reason, evidence, scope)


def ng(
    reason: str,
    evidence: AuditEvidence | None,
    *,
    scope: ClauseScope | None = None,
    severity: Literal["A", "B", "C"] | None = None,
    severity_reason: str | None = None,
) -> Verdict:
    return Verdict("NG", reason, evidence, scope, severity, severity_reason)


def unable(
    reason: str,
    evidence: AuditEvidence | None,
    *,
    scope: ClauseScope | None = None,
    fact_questions: tuple[FactQuestion, ...] = (),
    fact_evaluation: BooleanFactEvaluation | None = None,
) -> Verdict:
    return Verdict("UNABLE", reason, evidence, scope, fact_questions=fact_questions, fact_evaluation=fact_evaluation)


def na(reason: str, evidence: AuditEvidence | None, *, scope: ClauseScope | None = None) -> Verdict:
    return Verdict("NA", reason, evidence, scope)


def read_failure(cause: Exception, *, native: bool = False) -> Verdict:
    """Separate an unavailable original fact from a failed model or source read."""
    from documents.ai import AIError
    from documents.model_access import ModelUnavailable

    from audit.engine.rule_engine.context import ReadAbort
    from audit.tools.visual import VisualFactsUnavailable

    if isinstance(cause, VisualFactsUnavailable):
        return unable(str(cause), None)
    if isinstance(cause, ReadAbort):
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


CheckResult = ClauseProof | PreparedProof
Check = Callable[[Original, GroupContextInput], CheckResult]


@dataclass(frozen=True)
class Clause:
    identifier: str
    title: str | None
    formats: frozenset[str] | None
    check: Check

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
                diagnostic_points=(ExecutionDiagnostic(kind="execution_failed", point_id="execution"),),
            )
        except ClauseReadError as exc:
            return AuditResultItem(
                clause_id=self.identifier,
                classification=category,
                item=self.title or category,
                priority=exc.priority or priority,
                status="ERR",
                suggestions=str(exc),
                evidence=exc.evidence,
                checks_performed=exc.scope.execution_count if exc.scope is not None else (1 if exc.evidence and exc.evidence.sources else 0),
                diagnostic_points=(ExecutionDiagnostic(kind="execution_failed", point_id="execution"),),
            )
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

            from audit.engine.rule_engine.context import ReadAbort
            from audit.tools.read import FormInputError
            from audit.tools.visual import VisualFactsUnavailable

            with read(doc, batch) as reading:
                if isinstance(reading, (ClauseProof, PreparedProof)):
                    return reading
                facts, finish = reading
                try:
                    decision = check(facts)
                except (ReadAbort, VisualFactsUnavailable, FormInputError, FileDataError, UnavailableSourceError, AIError, ModelUnavailable) as exc:
                    failure = read_failure(exc)
                    if failure.status == "ERR":
                        logger.error("Clause %s: %s", identifier, type(exc).__name__)
                        placeholder = ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="read-error", scope_label="原件读取", reason=failure.reason)),))
                        finished = finish(placeholder)
                        ev = finished.evidence if isinstance(finished, PreparedProof) else None
                        prio = finished.priority if isinstance(finished, PreparedProof) else None
                        raise ClauseReadError(failure.reason, ev, priority=prio) from None
                    if failure.status == "NG":
                        file_source = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=FileSpan(), excerpt="")
                        decision = ClauseProof(
                            outcomes=(
                                Violated(
                                    defect=ScopeDefect(
                                        point_id="missing-structure",
                                        scope=ReadScope(total=1, checked=1),
                                        requirement="原件须包含条款要求的结构与字段",
                                        observation=failure.reason,
                                        rule_quote=quote_clause(clause_rule_text(doc, batch)),
                                        sources=(file_source,),
                                    )
                                ),
                            )
                        )
                    else:
                        decision = ClauseProof(
                            outcomes=(Undetermined(gap=UnreadGap(point_id="read-unavailable", scope_label="原件读取", reason=failure.reason)),),
                            fact_questions=failure.fact_questions,
                            fact_evaluation=failure.fact_evaluation,
                        )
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
