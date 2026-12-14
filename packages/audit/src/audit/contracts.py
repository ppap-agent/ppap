"""Shared contracts for cross-package orchestration."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Dict, List, Literal, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_serializer, model_validator

from audit.fact_questions import FactQuestion
from audit.kinds import PpapDocumentType, unidentified_type
from audit.models import EvidenceSource as EvidenceSource
from audit.models import _Text
from audit.proofs import ClauseProof, FactEvaluation, RuleGap


class RuleInput(BaseModel):
    """Engine-side rule input without ORM dependency."""

    model_config = ConfigDict(extra="forbid")

    rule_id: str
    type: Optional[str] = None
    rules: List[Dict[str, Any]] = Field(default_factory=list)
    appendix: List[Dict[str, Any]] = Field(default_factory=list)
    customers: List[str] = Field(default_factory=list)
    models: List[str] = Field(default_factory=list)
    parts: List[str] = Field(default_factory=list)

    @classmethod
    def of(cls, body: Mapping[str, Any], *, rule_id: str, appendix: List[Dict[str, Any]] | None = None) -> RuleInput:
        """Build from a rule body; its other fields belong to the checker directory and never enter the engine."""
        data = {key: value for key, value in body.items() if key in cls.model_fields}
        return cls.model_validate({**data, "rule_id": rule_id, **({} if appendix is None else {"appendix": appendix})})


class RuleItem(BaseModel):
    """Single parsed rule item used by checker implementations."""

    id: str
    category: str
    priority: Optional[str] = None
    rule_to_check: str
    type_of_rule: str


class AuditInput(BaseModel):
    """Engine-side audit input without ORM dependency."""

    audit_id: str
    file_url: str
    customer: Optional[str] = None
    model: Optional[str] = None
    part: Optional[str] = None
    content: Optional[str] = None
    file_metadata: Dict[str, Any] = Field(default_factory=dict)
    project_id: str = "default"


class UnavailableSourceError(OSError):
    """A frozen related source is unavailable for this execution attempt."""


class GroupContextInput(BaseModel):
    """Engine-side group context."""

    task_group_id: Optional[str] = None
    audit_at: datetime = Field(default_factory=datetime.now, validation_alias=AliasChoices("audit_at", "audit_date"))
    by_doc_type: Dict[str, List[AuditInput]] = Field(default_factory=dict)
    by_audit_id: Dict[str, AuditInput] = Field(default_factory=dict)
    rules_by_id: Dict[str, RuleInput] = Field(default_factory=dict)
    # Frozen input ID -> document type; None means the failed input type is unknown.
    unavailable_files: Dict[str, Optional[str]] = Field(default_factory=dict)

    @property
    def audit_date(self) -> date:
        return self.audit_at.date()

    @staticmethod
    def _doc_type_key(doc_type: PpapDocumentType | str) -> str:
        if isinstance(doc_type, PpapDocumentType):
            return doc_type.get_type_name()
        return str(doc_type)

    def get_files_by_type(self, doc_type: PpapDocumentType | str) -> List[AuditInput]:
        key = self._doc_type_key(doc_type)
        if any(unidentified_type(kind) or kind == key for kind in self.unavailable_files.values()):
            raise UnavailableSourceError("本轮冻结关联资料无法读取，不能完成本项核对。")
        return self.by_doc_type.get(key, [])


class EvidenceDiagnostic(BaseModel):
    """Stable, searchable explanation of an evidence limitation or failure."""

    code: str
    stage: Literal["conversion", "structure", "visual", "evaluation"]
    severity: Literal["info", "warning", "error"]
    message: str
    # Readers use this flag to report an unread requirement. The projected verdict comes from the clause proof.
    blocks_pass: bool | None = None


class _LocatedPoint(BaseModel):
    """A rule-local obligation on the already-bound result subject, not a cross-round fix identity."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    point_id: _Text
    merge_scope: Literal["clause", "file", "batch"] = "clause"
    sources: tuple[EvidenceSource, ...] = Field(min_length=1)


class MissingFieldPoint(_LocatedPoint):
    """An authoritative field was reached and blank, or its required slot absent from a fully checked region."""

    kind: Literal["missing_required_field"] = "missing_required_field"
    field: _Text


class BlockedByPoint(_LocatedPoint):
    """A named prerequisite was not met; not another supplier defect."""

    kind: Literal["blocked_by"] = "blocked_by"
    dependency_clause_id: _Text
    dependency_point_id: _Text


class MismatchPoint(_LocatedPoint):
    """Two already-bound comparable operands differ. Neither is an authorized edit target."""

    kind: Literal["mismatch"] = "mismatch"
    field: _Text
    expected_role: _Text
    actual_role: _Text
    expected: _Text
    actual: _Text
    # First the expected operand, then the actual operand, then any unit declarations.
    sources: tuple[EvidenceSource, ...] = Field(min_length=2)

    @model_validator(mode="after")
    def distinct_operands(self):
        expected, actual = self.sources[:2]
        if self.expected == self.actual or self.expected_role == self.actual_role or (expected.file_version_id, expected.locator) == (actual.file_version_id, actual.locator):
            raise ValueError("a mismatch needs distinct values, bound roles and source locations")
        return self


class OutOfRangePoint(_LocatedPoint):
    """A located value outside a bound imposed by this result's frozen clause."""

    kind: Literal["out_of_range"] = "out_of_range"
    rule_quote: _Text
    field: _Text
    value: Decimal = Field(allow_inf_nan=False)
    unit: _Text
    lower: Decimal | None = Field(default=None, allow_inf_nan=False)
    upper: Decimal | None = Field(default=None, allow_inf_nan=False)
    lower_inclusive: bool = True
    upper_inclusive: bool = True

    @model_validator(mode="after")
    def outside_declared_bounds(self):
        if self.lower is not None and self.upper is not None and (self.lower > self.upper or (self.lower == self.upper and not (self.lower_inclusive and self.upper_inclusive))):
            raise ValueError("empty required interval")
        below = self.lower is not None and (self.value < self.lower or self.value == self.lower and not self.lower_inclusive)
        above = self.upper is not None and (self.value > self.upper or self.value == self.upper and not self.upper_inclusive)
        if not below and not above:
            raise ValueError("no violated bound")
        return self


class UnreadPoint(_LocatedPoint):
    """A named part of the required scope could not be read. No conclusion of absence."""

    kind: Literal["unread"] = "unread"
    scope: _Text
    reason: _Text


class RuleUnderspecifiedPoint(_LocatedPoint):
    kind: Literal["rule_underspecified"] = "rule_underspecified"
    rule_quote: _Text
    question: _Text


class ConditionFailedPoint(_LocatedPoint):
    """A rule condition contradicted by original evidence, without a designated edit target."""

    kind: Literal["condition_failed"] = "condition_failed"
    requirement: _Text
    observation: _Text


class _DocumentPoint(BaseModel):
    """A document obligation located in a checked submission, not at a cell."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    point_id: _Text
    merge_scope: Literal["clause", "file", "batch"] = "clause"
    document: _Text
    part_number: _Text | None = None
    # Bound by the clause runner to the submitted inventory, never synthesized as a source position.
    checked_versions: tuple[_Text, ...] = ()
    sources: tuple[EvidenceSource, ...] = ()


class MissingDocumentPoint(_DocumentPoint):
    kind: Literal["missing_document"] = "missing_document"


class WrongDocumentPoint(_DocumentPoint):
    """The supplied candidate identifies a different part at a verified original location."""

    kind: Literal["wrong_document"] = "wrong_document"
    found_part_number: _Text
    sources: tuple[EvidenceSource, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def distinct_part_numbers(self):
        if not self.part_number or "".join(self.part_number.split()) == "".join(self.found_part_number.split()):
            raise ValueError("wrong document requires two distinct part numbers")
        return self


class ExecutionDiagnostic(BaseModel):
    """Host-observed inability to execute or publish a verified diagnosis; never a supplier obligation."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["execution_failed", "diagnostic_unavailable"]
    point_id: Literal["execution"] = "execution"
    sources: tuple[()] = ()


DiagnosticPoint = Annotated[
    MissingFieldPoint
    | BlockedByPoint
    | MismatchPoint
    | OutOfRangePoint
    | UnreadPoint
    | RuleUnderspecifiedPoint
    | ConditionFailedPoint
    | MissingDocumentPoint
    | WrongDocumentPoint
    | ExecutionDiagnostic,
    Field(discriminator="kind"),
]


class AuditEvidence(BaseModel):
    """Per-result evidence provenance exposed by the audit interface."""

    schema_version: Literal["1"] = "1"
    required: Literal["structure", "visual", "structure_or_visual"]
    used: Literal["none", "structure", "visual", "both"]
    source_format: Literal["xlsx", "xls", "xlsm", "pdf", "docx", "doc", "png", "jpg", "jpeg", "webp", "gif", "bmp", "tif", "tiff", "txt", "md"]
    prepared_format: Literal["xlsx", "xls", "xlsm", "pdf", "docx", "png", "jpg", "jpeg", "webp", "gif", "bmp", "tif", "tiff", "txt", "md"]
    conversion_strategies: tuple[str, ...] = ()
    sources: tuple[EvidenceSource, ...] = ()
    diagnostics: tuple[EvidenceDiagnostic, ...] = ()


class SeverityOverride(BaseModel):
    """A checker-assigned level that differs from the rule's default."""

    default: Optional[Literal["A", "B", "C"]] = None
    level: Literal["A", "B", "C"]
    reason: str = Field(min_length=4, max_length=500)


class AuditResultItem(BaseModel):
    """Engine-side audit output item."""

    classification: str
    item: str
    priority: str
    status: str
    suggestions: str
    evidence: Optional[AuditEvidence] = None
    diagnostic_points: tuple[DiagnosticPoint, ...] = ()
    clause_id: Optional[str] = None
    checks_performed: Optional[int] = None
    assertions_performed: int | None = Field(default=None, ge=0)
    empty_scope_basis: Optional[str] = None
    scope: Optional[dict[str, int]] = None
    clarifications: list[dict[str, Any]] = Field(default_factory=list)
    fact_questions: list[FactQuestion] = Field(default_factory=list, max_length=64)
    fact_evaluation: FactEvaluation | None = None
    # A level the checker assigns to an NG. It overrides the rule's default and
    # needs a factual reason; validate_results keeps level and verdict apart.
    severity: Optional[Literal["A", "B", "C"]] = None
    severity_reason: Optional[str] = Field(default=None, max_length=500)
    # Set only by validate_results: the recorded override of the rule default.
    severity_override: SeverityOverride | None = None
    proof: ClauseProof | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        data = handler(self)
        if self.proof is None:
            data.pop("proof", None)
        return data


_EVIDENCE_FORMATS = frozenset({"xlsx", "xls", "xlsm", "pdf", "docx", "doc", "png", "jpg", "jpeg", "webp", "gif", "bmp", "tif", "tiff", "txt", "md"})


def reviewed_finding_reason(reason: str, status: str, review: object) -> str:
    """Present the verified current reason with the original program verdict when a deep correction was accepted."""
    if not isinstance(review, dict) or review.get("decision") != "corrected" or review.get("status") != status:
        return reason
    labels = {"PASS": "符合", "NG": "不符合", "UNABLE": "无法判断", "ERR": "技术错误", "NA": "不适用"}
    previous = review.get("program_status")
    if not isinstance(previous, str) or previous not in labels or previous == status:
        return reason
    original = review.get("program_reason")
    detail = f"：{original[:300]}" if previous != "ERR" and isinstance(original, str) and original else ""
    return f"深度复核订正（程序原结论 {labels[previous]}{detail}）：{reason}"


def proof_result_fields(proof: ClauseProof, *, source_format: str, clause_id: str | None = None, prepared: AuditEvidence | Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Derive the existing result fields from the same typed proof."""
    sources = proof.cited_sources()
    kinds = {source.kind for source in sources}
    scope = proof.scope
    checks_performed = len(sources) if sources else (0 if proof.status in {"PASS", "NG", "NA"} else None)
    clarifications = []
    if clause_id:
        for point in proof.proof_points():
            if isinstance(point, RuleGap) and (candidate := point.to_clarification_candidate(clause_id=clause_id)):
                clarifications.append(candidate)
    evidence = (
        {
            "required": "structure_or_visual",
            "used": "both" if len(kinds) == 2 else next(iter(kinds), "none"),
            "source_format": source_format,
            "prepared_format": "docx" if source_format == "doc" else source_format,
            "sources": sources,
        }
        if source_format in _EVIDENCE_FORMATS or sources
        else None
    )
    if prepared is not None and evidence is not None:
        # The conversion receipt owns format and diagnostics. All witnesses come from the verified proof.
        receipt = prepared.model_dump() if isinstance(prepared, AuditEvidence) else prepared
        for key in ("required", "source_format", "prepared_format", "conversion_strategies", "diagnostics"):
            if key in receipt:
                evidence[key] = receipt[key]
    return {
        "status": proof.status,
        "suggestions": proof.derive_reason(),
        "proof": proof,
        "checks_performed": checks_performed,
        "assertions_performed": len(proof.outcomes),
        "empty_scope_basis": scope.empty_basis if scope else None,
        "scope": {"total": scope.total, "checked": scope.checked, "unknown": max(scope.total - scope.checked, len(scope.unread))} if scope else None,
        "clarifications": clarifications,
        "fact_questions": proof.fact_questions,
        "fact_evaluation": proof.fact_evaluation,
        "severity": proof.severity,
        "severity_reason": proof.severity_reason,
        "evidence": evidence,
    }
