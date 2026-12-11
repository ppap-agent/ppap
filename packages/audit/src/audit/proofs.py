"""Proofs of a clause verdict, with separate supplier defects and evidence gaps."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from decimal import Decimal
from typing import Annotated, Any, Literal, Self

from pydantic import Field, field_validator, model_serializer, model_validator

from audit.models import Artifact, EvidenceSource, Locator, _Text, public_locator
from audit.tools.compare import compact

MergeScope = Literal["clause", "file", "batch"]


class UnreadGap(Artifact):
    kind: Literal["unread_gap"] = "unread_gap"
    point_id: _Text
    merge_scope: MergeScope = "clause"
    scope_label: _Text
    reason: _Text
    sources: tuple[EvidenceSource, ...] = ()


class ReadScope(Artifact):
    total: int = Field(ge=0, strict=True)
    checked: int = Field(ge=0, strict=True)
    unread: tuple[UnreadGap, ...] = ()
    empty_basis: str | None = None
    searched_sources: tuple[EvidenceSource, ...] = ()

    @model_validator(mode="after")
    def valid_counts(self) -> Self:
        if self.checked > self.total:
            raise ValueError("read_scope_checked_exceeds_total")
        if self.empty_basis is not None and not self.empty_basis.strip():
            raise ValueError("empty_scope_basis_required")
        return self

    @property
    def is_complete(self) -> bool:
        return not self.unread and self.checked == self.total


def is_blank_token(raw: object, *, blank_tokens: Collection[str] = ()) -> bool:
    return raw is None or isinstance(raw, str) and not raw.strip() or compact(raw) in {compact(token) for token in blank_tokens if str(token).strip()}


def _match_text(value: str, *, compact_match: bool, case_insensitive: bool) -> str:
    normalized = "".join(value.split()) if compact_match else value.strip()
    return normalized.casefold() if case_insensitive else normalized


class NonEmptyExpect(Artifact):
    kind: Literal["non_empty"] = "non_empty"
    blank_tokens: tuple[str, ...] = ()

    def is_violated_by(self, actual: str) -> bool:
        return is_blank_token(actual, blank_tokens=self.blank_tokens)


class InSetExpect(Artifact):
    kind: Literal["in_set"] = "in_set"
    allowed: tuple[_Text, ...] = Field(min_length=1)
    case_insensitive: bool = False
    compact_match: bool = True

    def is_violated_by(self, actual: str) -> bool:
        normalized = _match_text(actual, compact_match=self.compact_match, case_insensitive=self.case_insensitive)
        return all(normalized != _match_text(item, compact_match=self.compact_match, case_insensitive=self.case_insensitive) for item in self.allowed)


def bound_value(actual: str, unit: str) -> Decimal | None:
    from audit.tools.read import decimal_value

    value = actual.strip()
    if unit and value.endswith(unit):
        return decimal_value(value.removesuffix(unit))
    if value.endswith("%"):
        return None
    return decimal_value(value)


class BoundsCriterion(Artifact):
    kind: Literal["in_bounds"] = "in_bounds"
    unit: _Text
    lower: Decimal | None = Field(default=None, allow_inf_nan=False)
    upper: Decimal | None = Field(default=None, allow_inf_nan=False)
    lower_inclusive: bool = True
    upper_inclusive: bool = True

    @model_validator(mode="after")
    def valid_interval(self) -> Self:
        validate_bounds(self.lower, self.upper, self.lower_inclusive, self.upper_inclusive)
        return self

    def accepts(self, actual: str) -> bool:
        amount = bound_value(actual, self.unit)
        return amount is not None and not violates_bounds(amount, self.lower, self.upper, self.lower_inclusive, self.upper_inclusive)


class InBoundsExpect(BoundsCriterion):
    value: Decimal = Field(allow_inf_nan=False)

    @model_validator(mode="after")
    def valid_violation(self) -> Self:
        if not violates_bounds(self.value, self.lower, self.upper, self.lower_inclusive, self.upper_inclusive):
            raise ValueError("target_expect_not_violated")
        return self

    def is_violated_by(self, actual: str) -> bool:
        return bound_value(actual, self.unit) == self.value and violates_bounds(self.value, self.lower, self.upper, self.lower_inclusive, self.upper_inclusive)


def validate_bounds(lower: Decimal | None, upper: Decimal | None, lower_inclusive: bool, upper_inclusive: bool) -> None:
    if lower is None and upper is None:
        raise ValueError("target_bound_required")
    if any(bound is not None and not bound.is_finite() for bound in (lower, upper)):
        raise ValueError("target_bound_requires_finite_number")
    if lower is not None and upper is not None and (lower > upper or lower == upper and not (lower_inclusive and upper_inclusive)):
        raise ValueError("target_bounds_empty")


def violates_bounds(value: Decimal, lower: Decimal | None, upper: Decimal | None, lower_inclusive: bool, upper_inclusive: bool) -> bool:
    below = lower is not None and (value < lower or value == lower and not lower_inclusive)
    above = upper is not None and (value > upper or value == upper and not upper_inclusive)
    return below or above


class EqualsExpect(Artifact):
    kind: Literal["equals"] = "equals"
    authority_value: _Text
    authority_source: EvidenceSource
    authority_role: _Text
    case_insensitive: bool = False
    compact_match: bool = True

    def is_violated_by(self, actual: str) -> bool:
        return _match_text(actual, compact_match=self.compact_match, case_insensitive=self.case_insensitive) != _match_text(
            self.authority_value, compact_match=self.compact_match, case_insensitive=self.case_insensitive
        )


TargetExpect = Annotated[NonEmptyExpect | InSetExpect | InBoundsExpect | EqualsExpect, Field(discriminator="kind")]


class SupplyDefect(Artifact):
    kind: Literal["supply_defect"] = "supply_defect"
    point_id: _Text
    merge_scope: MergeScope = "clause"
    mode: Literal["missing", "wrong_part"]
    document: _Text
    part_number: _Text | None = None
    found_part_number: _Text | None = None
    checked_versions: tuple[_Text, ...] = ()
    sources: tuple[EvidenceSource, ...] = ()

    @model_validator(mode="after")
    def valid_supply(self) -> Self:
        if self.mode == "missing":
            if self.found_part_number is not None:
                raise ValueError("missing_document_has_found_part")
        elif not self.part_number or not self.found_part_number or "".join(self.part_number.split()) == "".join(self.found_part_number.split()) or not self.sources:
            raise ValueError("wrong_part_requires_distinct_parts_and_source")
        return self


class TargetDefect(Artifact):
    kind: Literal["target_defect"] = "target_defect"
    point_id: _Text
    merge_scope: MergeScope = "clause"
    field: _Text
    source: EvidenceSource
    actual: str = ""
    expect: TargetExpect
    rule_quote: _Text
    unit_sources: tuple[EvidenceSource, ...] = ()

    @model_validator(mode="after")
    def valid_target(self) -> Self:
        if not self.expect.is_violated_by(self.actual):
            raise ValueError("target_expect_not_violated")
        if isinstance(self.expect, EqualsExpect):
            authority = self.expect.authority_source
            if (self.source.file_version_id, self.source.locator) == (authority.file_version_id, authority.locator):
                raise ValueError("target_and_authority_require_distinct_locations")
        return self


class TargetCheckpoint(Artifact):
    """A mandatory scalar check from the round's checker, bound before Deep review."""

    point_id: _Text
    field: _Text
    file_version_id: _Text
    locator: Locator
    source_kind: Literal["structure", "visual"]
    rule_quote: _Text
    expect: Annotated[NonEmptyExpect | InSetExpect | BoundsCriterion | EqualsExpect, Field(discriminator="kind")]
    merge_scope: MergeScope = "clause"
    unit_sources: tuple[EvidenceSource, ...] = ()

    def accepts(self, actual: str) -> bool:
        if isinstance(self.expect, BoundsCriterion):
            return self.expect.accepts(actual)
        return not self.expect.is_violated_by(actual)

    @classmethod
    def from_defect(cls, defect: TargetDefect) -> Self:
        expect = defect.expect
        criterion = BoundsCriterion.model_validate(expect.model_dump(exclude={"value"})) if isinstance(expect, InBoundsExpect) else expect
        return cls(
            point_id=defect.point_id,
            field=defect.field,
            file_version_id=defect.source.file_version_id,
            locator=defect.source.locator,
            source_kind=defect.source.kind,
            rule_quote=defect.rule_quote,
            expect=criterion,
            merge_scope=defect.merge_scope,
            unit_sources=defect.unit_sources,
        )


class ConflictDefect(Artifact):
    kind: Literal["conflict_defect"] = "conflict_defect"
    point_id: _Text
    merge_scope: MergeScope = "clause"
    field: _Text
    left_role: _Text
    right_role: _Text
    left_value: _Text
    right_value: _Text
    left_source: EvidenceSource
    right_source: EvidenceSource
    extra_sources: tuple[EvidenceSource, ...] = ()

    @model_validator(mode="after")
    def valid_conflict(self) -> Self:
        if self.left_role == self.right_role or self.left_value == self.right_value:
            raise ValueError("conflict_requires_distinct_roles_and_values")
        if (self.left_source.file_version_id, self.left_source.locator) == (self.right_source.file_version_id, self.right_source.locator):
            raise ValueError("conflict_requires_distinct_locations")
        return self


class ScopeDefect(Artifact):
    kind: Literal["scope_defect"] = "scope_defect"
    point_id: _Text
    merge_scope: MergeScope = "clause"
    requirement: _Text
    observation: _Text
    rule_quote: _Text
    scope: ReadScope
    sources: tuple[EvidenceSource, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def complete_scope(self) -> Self:
        if not self.scope.is_complete:
            raise ValueError("scope_defect_requires_complete_read_scope")
        return self


class RuleGap(Artifact):
    kind: Literal["rule_gap"] = "rule_gap"
    point_id: _Text
    merge_scope: MergeScope = "clause"
    rule_quote: _Text
    question: _Text
    sources: tuple[EvidenceSource, ...] = Field(min_length=1)

    def to_clarification_candidate(self, *, clause_id: str) -> dict[str, Any]:
        return {
            "clause_id": clause_id,
            "point_id": self.point_id,
            "rule_quote": self.rule_quote,
            "question": self.question,
            "sources": [source.model_dump(mode="json") for source in self.sources],
        }


class BlockedGap(Artifact):
    kind: Literal["blocked_gap"] = "blocked_gap"
    point_id: _Text
    merge_scope: MergeScope = "clause"
    dependency_clause_id: _Text
    dependency_point_id: _Text
    sources: tuple[EvidenceSource, ...] = Field(min_length=1)


Defect = Annotated[SupplyDefect | TargetDefect | ConflictDefect | ScopeDefect, Field(discriminator="kind")]
Gap = Annotated[UnreadGap | RuleGap | BlockedGap, Field(discriminator="kind")]
ProofPoint = Annotated[SupplyDefect | TargetDefect | ConflictDefect | ScopeDefect | UnreadGap | RuleGap | BlockedGap, Field(discriminator="kind")]

# Fact questions can freeze a defect before the verdict is known. Define them
# between Defect and ClauseProof so both use concrete Pydantic types.
PROMPT_LIMIT = 1000
FIELD_LIMIT = 256


class FactQuestion(Artifact):
    file_version_id: str = Field(min_length=1, max_length=128)
    field: str = Field(min_length=1, max_length=FIELD_LIMIT)
    prompt: str = Field(min_length=1, max_length=PROMPT_LIMIT)
    answer_type: Literal["boolean", "text"]
    locator: dict[str, Any]
    merge_scope: MergeScope = "clause"
    when_false: Defect | None = None

    @field_validator("locator")
    @classmethod
    def located(cls, value):
        location = public_locator(value)
        if location is None:
            raise ValueError("fact_question_location_required")
        return location

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        data = handler(self)
        if self.when_false is None:
            data.pop("when_false", None)
        return data


class BooleanFactEvaluation(Artifact):
    """An all-required visual check, frozen before any human answer exists."""

    kind: Literal["all_true"] = "all_true"
    file_version_id: str = Field(min_length=1)
    facts: dict[str, bool | None] = Field(min_length=1, max_length=64)
    description: str = Field(min_length=1, max_length=1000)
    when_false: dict[str, Defect] = Field(default_factory=dict)

    @field_validator("facts", mode="before")
    @classmethod
    def strict_facts(cls, value):
        if not isinstance(value, dict) or any(not isinstance(key, str) or not key or (item is not None and type(item) is not bool) for key, item in value.items()):
            raise ValueError("invalid_frozen_fact")
        return value

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        data = handler(self)
        if not self.when_false:
            data.pop("when_false", None)
        return data

    def evaluate(self, answers: Mapping[str, bool | str | None]) -> tuple[str, str]:
        status, reason, _ = self.evaluate_proof(answers)
        return status, reason

    def evaluate_proof(self, answers: Mapping[str, bool | str | None]) -> tuple[str, str, tuple[Defect, ...]]:
        facts = {field: answers.get(field) if observed is None else observed for field, observed in self.facts.items()}
        if any(value is False for value in facts.values()):
            defects = tuple(self.when_false[field] for field, observed in self.facts.items() if observed is None and answers.get(field) is False and field in self.when_false)
            return "NG", "人工确认原件存在不满足项：" + self.description, defects
        if all(value is True for value in facts.values()):
            return "PASS", "人工确认原件事实并确定性复算：" + self.description, ()
        return "UNABLE", "原件仍有未确认事实，尚不能判断：" + self.description, ()


class Met(Artifact):
    kind: Literal["met"] = "met"
    witnesses: tuple[EvidenceSource, ...] = Field(min_length=1)
    summary: str = ""


class NotApplicable(Artifact):
    kind: Literal["not_applicable"] = "not_applicable"
    basis: _Text
    witnesses: tuple[EvidenceSource, ...] = ()


class Violated(Artifact):
    kind: Literal["violated"] = "violated"
    defect: Defect


class Undetermined(Artifact):
    kind: Literal["undetermined"] = "undetermined"
    gap: Gap


PointOutcome = Annotated[Met | NotApplicable | Violated | Undetermined, Field(discriminator="kind")]


def _scope_sources(scope: ReadScope | None) -> tuple[EvidenceSource, ...]:
    if scope is None:
        return ()
    return (*scope.searched_sources, *(source for gap in scope.unread for source in gap.sources))


def _outcome_sources(outcome: PointOutcome) -> tuple[EvidenceSource, ...]:
    if isinstance(outcome, (Met, NotApplicable)):
        return outcome.witnesses
    if isinstance(outcome, Undetermined):
        return outcome.gap.sources
    defect = outcome.defect
    if isinstance(defect, TargetDefect):
        authority = (defect.expect.authority_source,) if isinstance(defect.expect, EqualsExpect) else ()
        return (defect.source, *authority, *defect.unit_sources)
    if isinstance(defect, ConflictDefect):
        return (defect.left_source, defect.right_source, *defect.extra_sources)
    if isinstance(defect, ScopeDefect):
        return (*defect.sources, *_scope_sources(defect.scope))
    return defect.sources


def _outcome_reason(outcome: PointOutcome) -> str:
    if isinstance(outcome, Met):
        return outcome.summary.strip() or "符合条款要求"
    if isinstance(outcome, NotApplicable):
        return f"本项不适用，依据为{outcome.basis}"
    if isinstance(outcome, Undetermined):
        gap = outcome.gap
        if isinstance(gap, UnreadGap):
            return f"尚未核实{gap.scope_label}，{gap.reason}"
        if isinstance(gap, RuleGap):
            return f"条文待澄清，{gap.question}"
        return f"待条款 {gap.dependency_clause_id} 的检查点 {gap.dependency_point_id} 完成后再判断"
    defect = outcome.defect
    if isinstance(defect, SupplyDefect):
        if defect.mode == "missing":
            return f"本轮资料缺少{defect.document}"
        return f"{defect.document}的件号为{defect.found_part_number}，要求为{defect.part_number}"
    if isinstance(defect, ConflictDefect):
        return f"{defect.field}不一致，{defect.left_role}为{defect.left_value}，{defect.right_role}为{defect.right_value}"
    if isinstance(defect, ScopeDefect):
        return f"要求{defect.requirement}，原件核查结果为{defect.observation}"
    actual = f"「{defect.actual.strip()}」" if defect.actual.strip() else "空白"
    expect = defect.expect
    if isinstance(expect, NonEmptyExpect):
        required = "必须填写有效值"
    elif isinstance(expect, InSetExpect):
        required = "允许值为" + "、".join(expect.allowed)
    elif isinstance(expect, EqualsExpect):
        required = f"应与{expect.authority_role}的值「{expect.authority_value}」一致"
    else:
        limits = []
        if expect.lower is not None:
            limits.append(f"{'不小于' if expect.lower_inclusive else '大于'} {expect.lower} {expect.unit}")
        if expect.upper is not None:
            limits.append(f"{'不大于' if expect.upper_inclusive else '小于'} {expect.upper} {expect.unit}")
        required = "应" + "且".join(limits)
    return f"{defect.field}实际为{actual}，{required}"


class ClauseProof(Artifact):
    target_checks: tuple[TargetCheckpoint, ...] = ()
    outcomes: tuple[PointOutcome, ...]
    notes: tuple[_Text, ...] = ()
    scope: ReadScope | None = None
    fact_questions: tuple[FactQuestion, ...] = ()
    fact_evaluation: BooleanFactEvaluation | None = None
    severity: Literal["A", "B", "C"] | None = None
    severity_reason: str | None = Field(default=None, max_length=500)

    @property
    def status(self) -> Literal["PASS", "NG", "UNABLE", "NA", "ERR"]:
        if not self.outcomes:
            return "ERR"
        if any(isinstance(outcome, Violated) for outcome in self.outcomes):
            return "NG"
        if self.fact_questions or any(isinstance(outcome, Undetermined) for outcome in self.outcomes):
            return "UNABLE"
        if self.scope is not None and not self.scope.is_complete:
            return "UNABLE"
        if all(isinstance(outcome, NotApplicable) for outcome in self.outcomes):
            return "NA"
        if self.scope is not None and self.scope.total == 0 and not self.scope.empty_basis:
            return "ERR"
        return "PASS"

    def required_target_checks(self) -> tuple[TargetCheckpoint, ...]:
        checks = {check.point_id: check for check in self.target_checks}
        for outcome in self.outcomes:
            if isinstance(outcome, Violated) and isinstance(outcome.defect, TargetDefect):
                checks.setdefault(outcome.defect.point_id, TargetCheckpoint.from_defect(outcome.defect))
        return tuple(checks.values())

    def cited_sources(self) -> tuple[EvidenceSource, ...]:
        sources = (source for outcome in self.outcomes for source in _outcome_sources(outcome))
        return tuple(dict.fromkeys((*sources, *_scope_sources(self.scope))))

    def proof_points(self) -> tuple[ProofPoint, ...]:
        points: list[ProofPoint] = [outcome.defect if isinstance(outcome, Violated) else outcome.gap for outcome in self.outcomes if isinstance(outcome, (Violated, Undetermined))]
        if self.scope is not None and self.scope.unread:
            seen = {point.point_id for point in points}
            for gap in self.scope.unread:
                if gap.point_id not in seen:
                    points.append(gap)
                    seen.add(gap.point_id)
        return tuple(points)

    def derive_reason(self) -> str:
        if self.status == "ERR":
            return "检查程序未提供有效的条款证明。"
        if self.status == "UNABLE" and not any(isinstance(outcome, Undetermined) for outcome in self.outcomes) and self.scope is not None and not self.scope.is_complete:
            if self.scope.unread:
                statements = [*(_outcome_reason(Undetermined(gap=gap)) for gap in self.scope.unread), *self.notes]
            else:
                statements = [f"原件仅核查 {self.scope.checked}/{self.scope.total} 项，尚不能判为通过", *self.notes]
            return "。".join(dict.fromkeys(statement.rstrip("。") for statement in statements)) + "。"
        statements = [*(_outcome_reason(outcome) for outcome in self.outcomes), *self.notes]
        return "。".join(dict.fromkeys(statement.rstrip("。") for statement in statements)) + "。"


def _joined_scope(proofs: Collection[ClauseProof]) -> ReadScope | None:
    scopes = [proof.scope for proof in proofs if proof.scope is not None]
    if not scopes:
        return None
    return ReadScope(
        total=sum(scope.total for scope in scopes),
        checked=sum(scope.checked for scope in scopes),
        unread=tuple(dict.fromkeys(gap for scope in scopes for gap in scope.unread)),
        empty_basis="；".join(dict.fromkeys(scope.empty_basis for scope in scopes if scope.empty_basis)) or None,
        searched_sources=tuple(dict.fromkeys(source for scope in scopes for source in scope.searched_sources)),
    )


def proof_all(*proofs: ClauseProof, scope: ReadScope | None = None, notes: tuple[str, ...] = ()) -> ClauseProof:
    outcomes = tuple(outcome for proof in proofs if proof.status != "ERR" for outcome in proof.outcomes)
    questions = tuple(question for proof in proofs for question in proof.fact_questions)
    unresolved = [proof for proof in proofs if proof.status in {"UNABLE", "ERR"}]
    if any(proof.status == "ERR" for proof in unresolved) and not any(isinstance(outcome, (Violated, Undetermined)) for outcome in outcomes):
        outcomes = ()
    evaluation = unresolved[0].fact_evaluation if len(unresolved) == 1 and unresolved[0].status == "UNABLE" else None
    return ClauseProof(
        outcomes=outcomes,
        target_checks=tuple(check for proof in proofs for check in proof.target_checks),
        scope=scope if scope is not None else _joined_scope(proofs),
        notes=(*[note for proof in proofs for note in proof.notes], *notes),
        fact_questions=questions,
        fact_evaluation=evaluation,
    )


def proof_any(*alternatives: ClauseProof, point_id: str, requirement: str, rule_quote: str, scope: ReadScope | None = None) -> ClauseProof:
    if all(proof.status == "NA" for proof in alternatives):
        return ClauseProof(outcomes=tuple(outcome for proof in alternatives for outcome in proof.outcomes if isinstance(outcome, NotApplicable)), scope=scope)
    for proof in alternatives:
        if proof.status == "PASS":
            return ClauseProof(outcomes=tuple(outcome for outcome in proof.outcomes if isinstance(outcome, Met)), notes=proof.notes, scope=scope or proof.scope)
    unresolved = [proof for proof in alternatives if proof.status in {"UNABLE", "ERR"}]
    if unresolved:
        gaps = tuple(outcome for proof in unresolved for outcome in proof.outcomes if isinstance(outcome, Undetermined))
        questions = tuple(question for proof in unresolved for question in proof.fact_questions)
        if not gaps and questions:
            gaps = (Undetermined(gap=UnreadGap(point_id=point_id, scope_label=requirement, reason="仍有备选项的原件事实待确认")),)
        return ClauseProof(outcomes=gaps, scope=scope, fact_questions=questions)

    rejected = [proof for proof in alternatives if proof.status == "NG"]
    sources = tuple(dict.fromkeys(source for proof in rejected for source in proof.cited_sources()))
    scopes = [proof.scope or ReadScope(total=1, checked=1) for proof in rejected]
    if scope is not None:
        sources = tuple(dict.fromkeys((*sources, *_scope_sources(scope))))
    unread = tuple(
        dict.fromkeys(
            [gap for read_scope in scopes for gap in read_scope.unread]
            + [point for proof in rejected for point in proof.proof_points() if isinstance(point, UnreadGap)]
            + list(scope.unread if scope else ())
        )
    )
    merged = ReadScope(
        total=scope.total if scope else sum(read_scope.total for read_scope in scopes),
        checked=scope.checked if scope else sum(read_scope.checked for read_scope in scopes),
        empty_basis=scope.empty_basis if scope else None,
        unread=unread,
        searched_sources=sources,
    )
    if not merged.is_complete or not all(read_scope.is_complete for read_scope in scopes) or not sources:
        unread_gaps = unread or (UnreadGap(point_id=point_id, scope_label=requirement, reason="缺少备选项的完整原件读取依据", sources=sources),)
        return ClauseProof(outcomes=tuple(Undetermined(gap=gap) for gap in unread_gaps), scope=merged)

    defect = ScopeDefect(
        point_id=point_id,
        requirement=requirement,
        observation="均不满足。" + " ".join(proof.derive_reason() for proof in rejected),
        rule_quote=rule_quote,
        scope=merged,
        sources=sources,
    )
    return ClauseProof(outcomes=(Violated(defect=defect),), scope=merged)
