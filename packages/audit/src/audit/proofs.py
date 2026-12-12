"""Proofs of a clause verdict, with separate supplier defects and evidence gaps."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self

from pydantic import Field, field_validator, model_serializer, model_validator

from audit.clause_execution import record_checkpoint
from audit.engine.checkers.date_utils import deadline_values, normalize_excel_date
from audit.models import Artifact, EvidenceSource, ExcelRange, Locator, _Text
from audit.tools.compare import FieldLabel, compact, contains_match, fold_ascii_width, split_tokens
from audit.tools.measurement_formula import BoundFormula, BoundOperands
from audit.tools.quantity_ir import same_spec_text

if TYPE_CHECKING:
    from documents.original import Original

    from audit.contracts import GroupContextInput
    from audit.tools.audit_ir import Read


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

    @classmethod
    def combine(cls, *scopes: ReadScope | None) -> ReadScope | None:
        """Combine the coverage of independent reads, keeping each gap and empty-scope basis."""
        reads = [scope for scope in scopes if scope is not None]
        if not reads:
            return None
        if len(reads) == 1:
            return reads[0]
        return cls(
            total=sum(scope.total for scope in reads),
            checked=sum(scope.checked for scope in reads),
            unread=tuple(dict.fromkeys(gap for scope in reads for gap in scope.unread)),
            empty_basis="；".join(dict.fromkeys(scope.empty_basis for scope in reads if scope.empty_basis)) or None,
            searched_sources=tuple(dict.fromkeys(source for scope in reads for source in scope.searched_sources)),
        )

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
    exempt_tokens: tuple[_Text, ...] = ()
    blank_tokens: tuple[str, ...] = ()
    case_insensitive: bool = False
    compact_match: bool = True

    each_token: bool = False

    def _matches(self, actual: str, choices: tuple[str, ...]) -> bool:
        if is_blank_token(actual, blank_tokens=self.blank_tokens):
            return False
        normalized = _match_text(actual, compact_match=self.compact_match, case_insensitive=self.case_insensitive)
        return any(normalized == _match_text(item, compact_match=self.compact_match, case_insensitive=self.case_insensitive) for item in choices)

    def exempts(self, actual: str) -> bool:
        return self._matches(actual, self.exempt_tokens)

    def is_violated_by(self, actual: str) -> bool:
        if self.exempts(actual):
            return False
        tokens = split_tokens(actual) if self.each_token else (actual,)
        return not tokens or any(not self._matches(token, self.allowed) for token in tokens)


def bound_value(actual: str, unit: str) -> Decimal | None:
    from audit.tools.read import decimal_value

    value = actual.strip()
    # These labels describe how the checker compares bare values; an original cannot append them as units.
    if unit not in {"原值", "无量纲", "比例"}:
        value = value.removesuffix(unit).rstrip()
    if value.endswith("%"):
        return None
    return decimal_value(value)


class DeadlineCriterion(Artifact):
    precision: Literal["day", "instant"]
    chinese_dates: bool = False

    def bind(self, audit_at: datetime) -> FutureDatesExpect:
        return FutureDatesExpect(policy=self, as_of=audit_at)


class FutureDatesExpect(Artifact):
    kind: Literal["future_dates"] = "future_dates"
    policy: DeadlineCriterion
    as_of: datetime

    def violation(self, actual: str) -> str | None:
        dates = deadline_values(actual, chinese_dates=self.policy.chinese_dates)
        if not dates:
            return "至少一个时间节点无法识别为日期"
        if self.policy.precision == "day":
            if any(value.date() <= self.as_of.date() for value in dates):
                return f"至少一个时间节点不晚于审核日 {self.as_of.date()}"
        elif any(value.replace(tzinfo=self.as_of.tzinfo) <= self.as_of for value in dates):
            return f"至少一个时间节点不晚于审核时刻 {self.as_of.isoformat(sep=' ')}"
        return None

    def is_violated_by(self, actual: str) -> bool:
        return self.violation(actual) is not None


class BoundsCriterion(Artifact):
    kind: Literal["in_bounds"] = "in_bounds"
    unit: _Text
    allowed_tokens: tuple[str, ...] = ()
    require_number: bool = False
    integer_only: bool = False
    lower: Decimal | None = Field(default=None, allow_inf_nan=False)
    upper: Decimal | None = Field(default=None, allow_inf_nan=False)
    lower_inclusive: bool = True
    upper_inclusive: bool = True

    operands: BoundOperands | None = None

    @property
    def declaration(self) -> BoundsCriterion | BoundFormula:
        return self.operands.formula if self.operands is not None else self

    @model_validator(mode="after")
    def valid_interval(self) -> Self:
        validate_bounds(self.lower, self.upper, self.lower_inclusive, self.upper_inclusive)
        if self.operands is not None:
            if self.operands.bounds() != (self.lower, self.upper):
                raise ValueError("measurement_formula_bounds_mismatch")
            if (self.unit, self.lower_inclusive, self.upper_inclusive, self.integer_only, self.allowed_tokens, self.require_number) != ("原值", True, True, False, (), True):
                raise ValueError("measurement_formula_comparison_mismatch")
        return self

    def accepts(self, actual: str) -> bool:
        return self.evaluate(actual) is True

    def evaluate(self, actual: str) -> bool | None:
        """Return None when the clause still needs a comparable quantity."""
        if self.allowed_tokens and "".join(actual.split()).casefold() in {"".join(token.split()).casefold() for token in self.allowed_tokens}:
            return True
        amount = bound_value(actual, self.unit)
        if amount is None:
            return False if self.require_number else None
        if self.integer_only and amount != amount.to_integral_value():
            return False
        return not violates_bounds(amount, self.lower, self.upper, self.lower_inclusive, self.upper_inclusive)


@dataclass(frozen=True)
class ConditionalCriterion:
    """The frozen clause selects which rows are subject to this criterion."""

    criterion: NonEmptyExpect | InSetExpect | BoundsCriterion | DeadlineCriterion | FutureDatesExpect
    rule_quote: str | None = None


ScalarCriterion = DeadlineCriterion | FutureDatesExpect | NonEmptyExpect | InSetExpect | BoundsCriterion | ConditionalCriterion | BoundFormula


class InBoundsExpect(BoundsCriterion):
    value: Decimal | None = Field(allow_inf_nan=False)

    @model_validator(mode="after")
    def valid_violation(self) -> Self:
        if self.value is None and not self.require_number or self.value is not None and self.accepts(str(self.value)):
            raise ValueError("target_expect_not_violated")
        return self

    def is_violated_by(self, actual: str) -> bool:
        return bound_value(actual, self.unit) == self.value and not self.accepts(actual)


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
    comparison: Literal["text", "calendar_day"] = "text"

    @model_validator(mode="after")
    def valid_authority(self) -> Self:
        if self.comparison == "calendar_day" and normalize_excel_date(self.authority_value) is None:
            raise ValueError("calendar_day_requires_a_valid_authority_date")
        return self

    def is_violated_by(self, actual: str) -> bool:
        if self.comparison == "calendar_day":
            return normalize_excel_date(actual) != normalize_excel_date(self.authority_value)
        return _match_text(actual, compact_match=self.compact_match, case_insensitive=self.case_insensitive) != _match_text(
            self.authority_value, compact_match=self.compact_match, case_insensitive=self.case_insensitive
        )


ScalarExpect = NonEmptyExpect | InSetExpect | EqualsExpect | FutureDatesExpect
TargetExpect = Annotated[ScalarExpect | InBoundsExpect, Field(discriminator="kind")]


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

    def identifies_part(self, original: str) -> bool:
        """Match a complete field, including bilingual title blocks. Layout spaces are insignificant."""
        if not self.found_part_number:
            return False
        wanted = "".join(self.found_part_number.split())
        for cell in original.split("\0"):
            written = re.sub(r"^(?:(?:图纸件号|客户零件号|产品件号|零件号|件号|物料编号|图号|图纸编号)\s*)?(?:(?:part|dwg|drawing)\s*(?:no\.?|number))?[:：\s]+", "", cell.strip(), flags=re.IGNORECASE)
            if wanted == "".join(written.split()):
                return True
        return False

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
    inline_label: FieldLabel | None = None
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
    inline_label: FieldLabel | None = None
    source_kind: Literal["structure", "visual"]
    rule_quote: _Text
    expect: Annotated[ScalarExpect | BoundsCriterion, Field(discriminator="kind")]
    merge_scope: MergeScope = "clause"
    unit_sources: tuple[EvidenceSource, ...] = ()

    @property
    def location_key(self) -> tuple[str, str, Locator]:
        return self.file_version_id, self.source_kind, self.locator

    def supporting_sources(self) -> tuple[EvidenceSource, ...]:
        if isinstance(self.expect, EqualsExpect):
            return (*self.unit_sources, self.expect.authority_source)
        if isinstance(self.expect, BoundsCriterion) and self.expect.operands:
            return (*self.unit_sources, *self.expect.operands.sources())
        return self.unit_sources

    def accepts(self, actual: str) -> bool:
        if isinstance(self.expect, InSetExpect) and self.expect.exempts(actual):
            return False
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
            inline_label=defect.inline_label,
            source_kind=defect.source.kind,
            rule_quote=defect.rule_quote,
            expect=criterion,
            merge_scope=defect.merge_scope,
            unit_sources=defect.unit_sources,
        )


class ValueComparison(StrEnum):
    TEXT = "text"
    COMPATIBILITY_TEXT = "compatibility_text"  # ASCII width variants only.
    SPECIFICATION = "specification"
    NORMALIZED_CONTAINMENT = "normalized_containment"

    def matches(self, left: str | None, right: str | None) -> bool | None:
        if not left or not right:
            return None
        if self == ValueComparison.NORMALIZED_CONTAINMENT:
            return contains_match(left, right)
        if left == right:
            return True
        if self == ValueComparison.SPECIFICATION:
            return same_spec_text(left, right)
        if self == ValueComparison.COMPATIBILITY_TEXT:
            return fold_ascii_width(left) == fold_ascii_width(right)
        return False


@dataclass(frozen=True, kw_only=True)
class RelationCriterion:
    """Ordered roles, the target document's side and the comparison selected by the clause."""

    left_role: str
    right_role: str
    target_side: Literal["left", "right"]
    comparison: ValueComparison
    merge_scope: MergeScope = "clause"

    def accepts(self, relation: RelationCheckpoint, target_version: str) -> bool:
        target = relation.left_source if self.target_side == "left" else relation.right_source
        return target.file_version_id == target_version and (relation.left_role, relation.right_role, relation.comparison, relation.merge_scope) == (
            self.left_role,
            self.right_role,
            self.comparison,
            self.merge_scope,
        )

    def checkpoint(self, point_id: str, field: str, *, left: Read[str], right: Read[str]) -> RelationCheckpoint:
        check = RelationCheckpoint(
            point_id=point_id,
            field=field,
            comparison=self.comparison,
            merge_scope=self.merge_scope,
            left_role=self.left_role,
            right_role=self.right_role,
            left_value=left.raw,
            left_source=left.source,
            left_inline_label=left.inline_label,
            right_value=right.raw,
            right_source=right.source,
            right_inline_label=right.inline_label,
        )
        record_checkpoint(check)
        return check


class RelationCheckpoint(Artifact):
    """A clause-bound comparison of two identified operands in the frozen originals."""

    point_id: _Text
    merge_scope: MergeScope = "clause"
    field: _Text
    comparison: ValueComparison = ValueComparison.TEXT
    left_role: _Text
    right_role: _Text
    left_value: _Text
    right_value: _Text
    left_source: EvidenceSource
    right_source: EvidenceSource
    left_inline_label: FieldLabel | None = None
    right_inline_label: FieldLabel | None = None

    def operands(self) -> tuple[tuple[str, EvidenceSource, FieldLabel | None], ...]:
        return ((self.left_value, self.left_source, self.left_inline_label), (self.right_value, self.right_source, self.right_inline_label))

    @model_validator(mode="after")
    def distinct_operands(self) -> Self:
        if self.left_role == self.right_role:
            raise ValueError("conflict_requires_distinct_roles_and_values")
        if (self.left_source.file_version_id, self.left_source.locator) == (self.right_source.file_version_id, self.right_source.locator):
            raise ValueError("conflict_requires_distinct_locations")
        return self

    def binds(self, defect: ConflictDefect) -> bool:
        def binding(pair: RelationCheckpoint) -> tuple:
            sites = tuple((value, source.location_key, label) for value, source, label in pair.operands())
            return pair.point_id, pair.field, pair.comparison, pair.merge_scope, pair.left_role, pair.right_role, sites

        return binding(self) == binding(defect)

    def evaluate(self) -> bool | None:
        return self.comparison.matches(self.left_value, self.right_value)

    def violation(self, *, extra_sources: tuple[EvidenceSource, ...] = ()) -> ConflictDefect:
        return ConflictDefect(**self.model_dump(), extra_sources=extra_sources)


Checkpoint = TargetCheckpoint | RelationCheckpoint


class ConflictDefect(RelationCheckpoint):
    kind: Literal["conflict_defect"] = "conflict_defect"
    extra_sources: tuple[EvidenceSource, ...] = ()

    def checkpoint(self) -> RelationCheckpoint:
        return RelationCheckpoint.model_validate(self.model_dump(include=set(RelationCheckpoint.model_fields)))

    @model_validator(mode="after")
    def valid_conflict(self) -> Self:
        if self.evaluate() is not False:
            raise ValueError("conflict_requires_distinct_roles_and_values")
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
    mode: Literal["clarify", "review"] = "clarify"
    kind: Literal["rule_gap"] = "rule_gap"
    point_id: _Text
    merge_scope: MergeScope = "clause"
    rule_quote: _Text
    question: _Text
    sources: tuple[EvidenceSource, ...] = Field(min_length=1)

    def to_clarification_candidate(self, *, clause_id: str) -> dict[str, Any] | None:
        if self.mode == "review":
            return None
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
    locator: Locator
    merge_scope: MergeScope = "clause"
    when_false: Defect | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        data = handler(self)
        if self.when_false is None:
            data.pop("when_false", None)
        return data


class BooleanFactEvaluation(Artifact):
    """An all-required visual check, frozen before any human answer exists."""

    kind: Literal["all_true"] = "all_true"
    resolves_point: _Text | None = None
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

    def resolve(self, answers: Mapping[str, bool | str | None]) -> dict[str, bool | None]:
        """Only a Boolean answer may fill a previously unknown Boolean observation."""
        return {field: observed if observed is not None else answer if isinstance(answer := answers.get(field), bool) else None for field, observed in self.facts.items()}


class AllOf(Artifact):
    kind: Literal["all"] = "all"
    branches: tuple[ClauseProof, ...] = Field(min_length=1)
    scope: ReadScope | None = None
    notes: tuple[_Text, ...] = ()

    def compose(self, branches: tuple[ClauseProof, ...]) -> ClauseProof:
        return proof_all(*branches, scope=self.scope, notes=self.notes)


class AnyOf(Artifact):
    kind: Literal["any"] = "any"
    branches: tuple[ClauseProof, ...] = Field(min_length=2)
    scope: ReadScope | None = None
    point_id: _Text
    requirement: _Text
    rule_quote: _Text

    def compose(self, branches: tuple[ClauseProof, ...]) -> ClauseProof:
        return proof_any(*branches, scope=self.scope, point_id=self.point_id, requirement=self.requirement, rule_quote=self.rule_quote)


FactEvaluation = BooleanFactEvaluation | AllOf | AnyOf


class Met(Artifact):
    kind: Literal["met"] = "met"
    point_id: _Text | None = Field(default=None, exclude_if=lambda value: value is None)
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


def observed_defect(point_id: str, requirement: str, observation: str, rule_quote: str, sources: Iterable[EvidenceSource | None]) -> Violated | Undetermined:
    """All named operands are required. Other observations of the file cannot replace them."""
    operands = tuple(dict.fromkeys(sources))
    located = tuple(source for source in operands if source is not None)
    if not located or len(located) != len(operands):
        return Undetermined(gap=UnreadGap(point_id=point_id, scope_label=requirement, reason="未能定位本项所需的原件证据。", sources=located))
    scope = ReadScope(total=len(located), checked=len(located), searched_sources=located)
    return Violated(defect=ScopeDefect(point_id=point_id, requirement=requirement, observation=observation, rule_quote=rule_quote, scope=scope, sources=located))


def distinct_points(outcomes: Iterable[PointOutcome]) -> tuple[PointOutcome, ...]:
    """Name independent observations of the same obligation before binding review edits."""
    seen: Counter[str] = Counter()
    result = []
    for outcome in outcomes:
        if isinstance(outcome, (Violated, Undetermined)):
            key = outcome.defect.point_id if isinstance(outcome, Violated) else outcome.gap.point_id
            seen[key] += 1
            if seen[key] > 1:
                rename = {"point_id": f"{key}#{seen[key]}"}
                outcome = Violated(defect=outcome.defect.model_copy(update=rename)) if isinstance(outcome, Violated) else Undetermined(gap=outcome.gap.model_copy(update=rename))
        result.append(outcome)
    return tuple(result)


def _scope_sources(scope: ReadScope | None) -> tuple[EvidenceSource, ...]:
    if scope is None:
        return ()
    return (*scope.searched_sources, *(source for gap in scope.unread for source in gap.sources))


def outcome_sources(outcome: PointOutcome) -> tuple[EvidenceSource, ...]:
    if isinstance(outcome, (Met, NotApplicable)):
        return outcome.witnesses
    if isinstance(outcome, Undetermined):
        return outcome.gap.sources
    defect = outcome.defect
    if isinstance(defect, TargetDefect):
        authority = (defect.expect.authority_source,) if isinstance(defect.expect, EqualsExpect) else ()
        operands = defect.expect.operands.sources() if isinstance(defect.expect, InBoundsExpect) and defect.expect.operands else ()
        return (defect.source, *authority, *defect.unit_sources, *operands)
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
            return f"本项需人工核对，{gap.question}" if gap.mode == "review" else f"条文待澄清，{gap.question}"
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
        if expect.exempt_tokens:
            required += "，原值为" + "、".join(expect.exempt_tokens) + "时豁免"
    elif isinstance(expect, FutureDatesExpect):
        required = expect.violation(defect.actual) or ""
    elif isinstance(expect, EqualsExpect):
        required = f"应与{expect.authority_role}的值「{expect.authority_value}」一致"
    elif expect.operands is not None:
        required = expect.operands.describe_bounds(expect.lower, expect.upper)
    else:
        limits = []
        if expect.lower is not None:
            limits.append(f"{'不小于' if expect.lower_inclusive else '大于'} {expect.lower} {expect.unit}")
        if expect.upper is not None:
            limits.append(f"{'不大于' if expect.upper_inclusive else '小于'} {expect.upper} {expect.unit}")
        if expect.integer_only:
            limits.append("为整数")
        required = "应" + "且".join(limits)
        if expect.allowed_tokens:
            required += "，或填写" + "、".join(token or "空白" for token in expect.allowed_tokens)
    return f"{defect.field}实际为{actual}，{required}"


class DiagramLink(Artifact):
    """A traced arrow on a rendered page, with verbatim labels at both ends."""

    origin: _Text
    destination: _Text
    box: tuple[int, int, int, int]

    @model_validator(mode="after")
    def in_image(self) -> Self:
        left, top, right, bottom = self.box
        if not (0 <= left < right <= 1000 and 0 <= top < bottom <= 1000):
            raise ValueError("invalid_diagram_box")
        return self


class DiagramPage(Artifact):
    """An observed page. A missing page and a page searched without a link are distinct."""

    sheet: str | None
    page: int = Field(ge=1)
    link: DiagramLink | None


class ClauseProof(Artifact):
    diagram_pages: tuple[DiagramPage, ...] = Field(default=(), exclude_if=lambda pages: not pages)
    relation_checks: tuple[RelationCheckpoint, ...] = ()
    target_checks: tuple[TargetCheckpoint, ...] = ()
    outcomes: tuple[PointOutcome, ...]
    notes: tuple[_Text, ...] = ()
    scope: ReadScope | None = None
    fact_questions: tuple[FactQuestion, ...] = ()
    fact_evaluation: FactEvaluation | None = None
    composition: AllOf | AnyOf | None = Field(default=None, exclude_if=lambda value: value is None)
    severity: Literal["A", "B", "C"] | None = None
    severity_reason: str | None = Field(default=None, max_length=500)

    @property
    def status(self) -> Literal["PASS", "NG", "UNABLE", "NA", "ERR"]:
        if not self.outcomes:
            return "ERR"
        if any(isinstance(outcome, Violated) for outcome in self.outcomes):
            return "NG"
        if self.fact_questions or self.fact_evaluation is not None or any(isinstance(outcome, Undetermined) for outcome in self.outcomes):
            return "UNABLE"
        if self.scope is not None and not self.scope.is_complete:
            return "UNABLE"
        if all(isinstance(outcome, NotApplicable) for outcome in self.outcomes):
            return "NA"
        if self.scope is not None and self.scope.total == 0 and not self.scope.empty_basis:
            return "ERR"
        return "PASS"

    def with_confirmed_facts(self, version: str, answers: Mapping[str, object], *, check_branch: Callable[[ClauseProof], None] | None = None) -> ClauseProof:
        """Evaluate the clause's frozen questions at their original locations."""
        formula = self.fact_evaluation
        if isinstance(formula, (AllOf, AnyOf)):
            branches = tuple(branch.with_confirmed_facts(version, answers, check_branch=check_branch) for branch in formula.branches)
            if check_branch is not None:
                for branch in branches:
                    if branch.status != "ERR":
                        check_branch(branch)
            return self.recompose(formula, branches)
        answered: set[str] = set()
        resolved: set[str] = set()
        added: list[PointOutcome] = []
        for q in self.fact_questions:
            value = answers.get(q.field)
            if q.file_version_id != version or q.answer_type != "boolean" or not isinstance(value, bool):
                continue
            in_formula = formula is not None and formula.file_version_id == version and q.field in formula.facts
            if in_formula and formula is not None and formula.facts[q.field] is not None:
                continue
            frozen_defect = formula.when_false.get(q.field) if in_formula and formula else None
            if frozen_defect and q.when_false and frozen_defect != q.when_false:
                raise ValueError("conflicting_fact_predicates")
            defect = q.when_false or frozen_defect
            if defect and not any(s.file_version_id == version and s.locator == q.locator for s in outcome_sources(Violated(defect=defect))):
                raise ValueError("fact_defect_at_other_location")
            if value and in_formula:
                source = EvidenceSource(file_version_id=version, kind="visual", locator=q.locator, excerpt=f"{q.field}=True")
                added.append(Met(witnesses=(source,), summary=f"人工确认「{q.prompt}」的回答为是"))
            elif not value and defect is not None:
                added.append(Violated(defect=defect))
            else:
                continue
            answered.add(q.field)
            resolved.add(q.field)
            if defect:
                resolved.add(defect.point_id)
        pending = formula
        if formula is not None and formula.file_version_id == version:
            remaining = {field: value for field, value in formula.facts.items() if field not in answered}
            if all(value is True for value in remaining.values()):
                if formula.resolves_point:
                    resolved.add(formula.resolves_point)
                pending = None
            elif answered:
                pending = formula.model_copy(update={"facts": remaining})
        kept = tuple(o for o in self.outcomes if not (isinstance(o, Undetermined) and isinstance(o.gap, UnreadGap) and o.gap.point_id in resolved))
        scope = self.scope
        if scope and scope.unread:
            scope = scope.model_copy(update={"unread": tuple(gap for gap in scope.unread if gap.point_id not in resolved)})
        return self.model_copy(
            update={
                "outcomes": tuple(dict.fromkeys((*kept, *added))),
                "scope": scope,
                "fact_questions": tuple(q for q in self.fact_questions if q.file_version_id != version or q.field not in answered),
                "fact_evaluation": pending,
            }
        )

    def branch_proof(self) -> AllOf | AnyOf | None:
        """The operator used to derive this result, whether or not it needs an answer."""
        return self.fact_evaluation if isinstance(self.fact_evaluation, (AllOf, AnyOf)) else self.composition

    def recompose(self, operator: AllOf | AnyOf, branches: tuple[ClauseProof, ...]) -> ClauseProof:
        """Apply the same operator to new facts, preserving the clause's independent checks and annotations."""
        before = operator.compose(operator.branches)
        result = operator.compose(branches)
        order = {outcome: index for index, outcome in enumerate(self.outcomes)}
        return result.model_copy(
            update={
                "outcomes": tuple(sorted(result.outcomes, key=lambda item: order.get(item, len(self.outcomes)))),
                "target_checks": tuple(dict.fromkeys((*result.target_checks, *(c for c in self.target_checks if c not in before.target_checks)))),
                "relation_checks": tuple(dict.fromkeys((*result.relation_checks, *(c for c in self.relation_checks if c not in before.relation_checks)))),
                "notes": tuple(dict.fromkeys((*result.notes, *(n for n in self.notes if n not in before.notes)))),
                "severity": self.severity if self.severity != before.severity else result.severity,
                "severity_reason": self.severity_reason if self.severity_reason != before.severity_reason else result.severity_reason,
            }
        )

    def evaluated_checkpoints(self) -> set[Checkpoint]:
        found: set[Checkpoint] = {*self.target_checks, *self.relation_checks}
        if operator := self.branch_proof():
            for branch in operator.branches:
                found.update(branch.evaluated_checkpoints())
        return found

    def required_target_checks(self) -> tuple[TargetCheckpoint, ...]:
        checks = {check.point_id: check for check in self.target_checks}
        for outcome in self.outcomes:
            if isinstance(outcome, Violated) and isinstance(outcome.defect, TargetDefect):
                checks.setdefault(outcome.defect.point_id, TargetCheckpoint.from_defect(outcome.defect))
        return tuple(checks.values())

    def _comparison_sources(self) -> tuple[EvidenceSource, ...]:
        operands = (source for pair in self.relation_checks for source in (pair.left_source, pair.right_source))
        fields = (source for check in self.target_checks for source in check.supporting_sources())
        return (*operands, *fields)

    def cited_sources(self) -> tuple[EvidenceSource, ...]:
        sources = (source for outcome in self.outcomes for source in outcome_sources(outcome))
        return tuple(dict.fromkeys((*sources, *self._comparison_sources(), *_scope_sources(self.scope))))

    def placeholder_counterexamples(self) -> set[EvidenceSource]:
        """Only these sources can show a displayed error without also attesting a regular value."""
        placeholders: set[EvidenceSource] = set()
        other = set(self._comparison_sources())
        for outcome in self.outcomes:
            if isinstance(outcome, Violated) and isinstance(point := outcome.defect, TargetDefect):
                expect = point.expect
                blank = isinstance(expect, NonEmptyExpect) and point.actual in expect.blank_tokens
                invalid_number = isinstance(expect, InBoundsExpect) and expect.require_number and expect.value is None
                if point.inline_label is None and point.actual == point.source.excerpt and (blank or invalid_number):
                    placeholders.add(point.source)
                    other.update(point.unit_sources)
                    continue
            other.update(outcome_sources(outcome))
        return placeholders - other

    def unread_locations(self) -> set[EvidenceSource]:
        """An unread fact or a search window locates an area without asserting its contents."""
        unresolved = {s for p in self.proof_points() if isinstance(p, UnreadGap) for s in p.sources if not s.excerpt.strip()}
        if self.scope is not None:
            # Finding a witness inside a search window does not require reading unrelated cells.
            # A range also used as a witness or a counterexample must still be readable.
            unresolved.update(s for s in self.scope.searched_sources if isinstance(s.locator, ExcelRange) and not s.excerpt.strip())
        if unresolved:
            for outcome in self.outcomes:
                if not (isinstance(outcome, Undetermined) and isinstance(outcome.gap, UnreadGap)):
                    unresolved.difference_update(outcome_sources(outcome))
            unresolved.difference_update(self._comparison_sources())
        return unresolved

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
        unresolved = [outcome for outcome in self.outcomes if isinstance(outcome, (Violated, Undetermined))]
        statements = [*(_outcome_reason(outcome) for outcome in unresolved or self.outcomes), *self.notes]
        return "。".join(dict.fromkeys(statement.rstrip("。") for statement in statements)) + "。"


def _joined_scope(proofs: Collection[ClauseProof], outer: ReadScope | None) -> ReadScope | None:
    scopes = [proof.scope for proof in proofs if proof.scope is not None]
    if outer is not None:
        scopes.append(outer)
    # Predicates reading the same located range can share its coverage receipt.
    located = dict.fromkeys(scope for scope in scopes if scope.searched_sources)
    return ReadScope.combine(*located, *(scope for scope in scopes if not scope.searched_sources))


def proof_all(*proofs: ClauseProof, scope: ReadScope | None = None, notes: tuple[str, ...] = ()) -> ClauseProof:
    outcomes = tuple(outcome for proof in proofs if proof.status != "ERR" for outcome in proof.outcomes)
    questions = tuple(question for proof in proofs for question in proof.fact_questions)
    unresolved = [proof for proof in proofs if proof.status in {"UNABLE", "ERR"}]
    if any(proof.status == "ERR" for proof in unresolved) and not any(isinstance(outcome, (Violated, Undetermined)) for outcome in outcomes):
        outcomes = ()
    evaluation: FactEvaluation | None = None
    if len(proofs) == 1 and not (scope or notes):
        evaluation = proofs[0].fact_evaluation
    elif questions or any(proof.fact_evaluation is not None for proof in proofs):
        evaluation = AllOf(branches=proofs, scope=scope, notes=notes)
    composition = None
    if evaluation is None and any(proof.composition for proof in proofs):
        composition = proofs[0].composition if len(proofs) == 1 and not (scope or notes) else AllOf(branches=proofs, scope=scope, notes=notes)
    return ClauseProof(
        composition=composition,
        outcomes=outcomes,
        target_checks=tuple(check for proof in proofs for check in proof.target_checks),
        relation_checks=tuple(check for proof in proofs for check in proof.relation_checks),
        scope=_joined_scope(proofs, scope),
        notes=(*[note for proof in proofs for note in proof.notes], *notes),
        fact_questions=questions,
        fact_evaluation=evaluation,
    )


def proof_any(*alternatives: ClauseProof, point_id: str, requirement: str, rule_quote: str, scope: ReadScope | None = None) -> ClauseProof:
    result = _select_alternative(alternatives, point_id, requirement, rule_quote, scope)
    # A review that questions a different alternative leaves the winning branch intact.
    keep_branches = result.status == "PASS" or any(branch.target_checks or branch.relation_checks or branch.branch_proof() for branch in alternatives)
    if len(alternatives) > 1 and result.fact_evaluation is None and keep_branches:
        choice = AnyOf(branches=alternatives, point_id=point_id, requirement=requirement, rule_quote=rule_quote, scope=scope)
        return result.model_copy(update={"composition": choice})
    return result


def _select_alternative(alternatives: tuple[ClauseProof, ...], point_id: str, requirement: str, rule_quote: str, scope: ReadScope | None) -> ClauseProof:
    search_open = scope is not None and not scope.is_complete
    if len(alternatives) == 1:
        proof = alternatives[0]
        if scope is None or search_open and proof.status == "PASS":
            return proof
        if not search_open or proof.status != "NG":
            return proof_all(proof, scope=scope)
    if all(proof.status == "NA" for proof in alternatives):
        return proof_all(*alternatives, scope=scope)
    for proof in alternatives:
        if proof.status == "PASS":
            return proof.model_copy(update={"scope": proof.scope if search_open else _joined_scope((proof,), scope)})
    unresolved = [proof for proof in alternatives if proof.status in {"UNABLE", "ERR"}]
    if unresolved:
        # Keep the evidence for pending alternatives, including incomplete
        # reads that have no separate Undetermined outcome.
        pending = [proof for proof in unresolved if proof.status == "UNABLE"]
        return ClauseProof(
            outcomes=tuple(outcome for proof in pending for outcome in proof.outcomes),
            scope=_joined_scope(pending, scope),
            fact_questions=tuple(question for proof in pending for question in proof.fact_questions),
            fact_evaluation=(
                AnyOf(branches=alternatives, scope=scope, point_id=point_id, requirement=requirement, rule_quote=rule_quote)
                if any(proof.fact_questions or proof.fact_evaluation is not None for proof in pending)
                else None
            ),
        )

    # Each alternative already has a counterexample or is inapplicable. An
    # unread sibling inside a rejected conjunction cannot make it pass.
    exclusions = []
    for proof in alternatives:
        known = tuple(outcome for outcome in proof.outcomes if not isinstance(outcome, Undetermined))
        coverage = proof.scope
        if coverage is None or not coverage.is_complete or len(known) != len(proof.outcomes):
            # Count this excluded alternative, without claiming to have read its other fields.
            coverage = ReadScope(total=1, checked=1)
        exclusions.append(ClauseProof(outcomes=known, scope=coverage))
    failed = proof_all(*exclusions)
    assert failed.scope is not None
    merged = scope if scope is not None else failed.scope
    sources = tuple(dict.fromkeys((*failed.cited_sources(), *merged.searched_sources)))
    merged = merged.model_copy(update={"searched_sources": sources})
    if not merged.is_complete:
        # The outer search may still turn up another, successful alternative.
        gaps = merged.unread or (UnreadGap(point_id=point_id, scope_label=requirement, reason="备选项的查找范围尚不完整", sources=sources),)
        return ClauseProof(outcomes=tuple(Undetermined(gap=gap) for gap in gaps), scope=merged)

    defect = ScopeDefect(
        point_id=point_id,
        requirement=requirement,
        observation="没有可满足条款的备选项。" + " ".join(proof.derive_reason() for proof in exclusions),
        rule_quote=rule_quote,
        scope=merged,
        sources=sources,
    )
    return ClauseProof(outcomes=(Violated(defect=defect),), scope=merged)


@dataclass(frozen=True)
class SearchHit:
    source: EvidenceSource
    description: str


@dataclass(frozen=True)
class ClosedSearch:
    """A failed existential needs the actual regions searched and a description of what was absent."""

    regions: tuple[EvidenceSource, ...]
    absent: Mapping[str, str]
    description: str

    def __post_init__(self) -> None:
        if not self.regions:
            raise ValueError("missing_search_regions")


@dataclass(frozen=True)
class SearchFacts:
    hits: Mapping[str, SearchHit]
    remainder: ClosedSearch | tuple[Undetermined, ...] = ()
    diagram_pages: tuple[DiagramPage, ...] = ()


@dataclass(frozen=True)
class SearchCriterion:
    """Each named requirement needs one match. One original site may establish several requirements."""

    prefix: str
    rule_quote: str
    requirements: Mapping[str, str]

    def __post_init__(self) -> None:
        if not self.requirements:
            raise ValueError("empty_search_requirements")
        object.__setattr__(self, "requirements", MappingProxyType(dict(self.requirements)))

    def prove(self, facts: SearchFacts) -> ClauseProof:
        if facts.hits.keys() - self.requirements.keys():
            raise ValueError("invalid_search_requirement")
        missing = [name for name in self.requirements if name not in facts.hits]
        remainder = facts.remainder
        outcomes: list[PointOutcome] = []
        notes: tuple[str, ...] = ()
        if isinstance(remainder, ClosedSearch):
            if set(missing) != remainder.absent.keys():
                raise ValueError("inconsistent_search_result")
            scope = ReadScope(total=len(remainder.regions), checked=len(remainder.regions), searched_sources=remainder.regions)
            for name in missing:
                outcomes.append(
                    Violated(
                        defect=ScopeDefect(
                            point_id=f"{self.prefix}:{name}",
                            rule_quote=self.rule_quote,
                            requirement=self.requirements[name],
                            observation=remainder.absent[name],
                            sources=remainder.regions,
                            scope=scope,
                        )
                    )
                )
            notes = (remainder.description,)
        elif bool(missing) != bool(remainder):
            raise ValueError("unaccounted_search_requirement")
        else:
            outcomes.extend(remainder)
        for name in self.requirements:
            if hit := facts.hits.get(name):
                outcomes.append(Met(point_id=f"{self.prefix}:{name}", witnesses=(hit.source,), summary=hit.description))
        return ClauseProof(outcomes=tuple(outcomes), notes=notes, diagram_pages=facts.diagram_pages)

    def covers(self, proof: ClauseProof) -> bool:
        if proof.fact_questions or proof.fact_evaluation or proof.composition or proof.target_checks or proof.relation_checks:
            return False
        remaining = {f"{self.prefix}:{name}": requirement for name, requirement in self.requirements.items()}
        for outcome in proof.outcomes:
            if isinstance(outcome, Met) and outcome.point_id and len(outcome.witnesses) == 1:
                if remaining.pop(outcome.point_id, None) is None:
                    return False
            elif isinstance(outcome, Violated) and isinstance(outcome.defect, ScopeDefect):
                defect = outcome.defect
                if remaining.pop(defect.point_id, None) != defect.requirement or defect.rule_quote != self.rule_quote:
                    return False
            elif not isinstance(outcome, Undetermined):
                return False
        return bool(remaining) == (proof.status == "UNABLE")


@dataclass(frozen=True)
class BoundSearch:
    criterion: SearchCriterion
    select: Callable[[Original, GroupContextInput, tuple[DiagramPage, ...]], SearchFacts]


FieldCriterion = ScalarCriterion | RelationCriterion | tuple[ScalarCriterion | RelationCriterion, ...]


@dataclass(frozen=True)
class DecimalPlaces:
    """A printed number may include units. A numeric cell may instead meet the rule by its raw value."""

    places: int
    basis: Literal["printed_number", "numeric_cell"]


@dataclass(frozen=True)
class Marked:
    symbols: str


@dataclass(frozen=True)
class ContainsDigit:
    """Any decimal digit in the original text, with or without a unit."""


@dataclass(frozen=True)
class DelimitedPair:
    separator: str
    left: str
    right: str
    code_prefix: bool = False

    def accepts(self, value: str) -> bool:
        if self.code_prefix:
            code, _, name = "".join(value.split()).partition(self.separator)
            return code.isascii() and code.isalnum() and bool(name)
        parts = value.split(self.separator)
        return len(parts) == 2 and all(part.strip() for part in parts)


@dataclass(frozen=True)
class TriggeredColumn:
    """Read every declared status. A matching value requires an existential witness in the detail column."""

    customer: str
    statuses: tuple[str, ...]
    trigger: InSetExpect
    column: str
    written: NonEmptyExpect
    require_each: bool

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return {}


@dataclass(frozen=True)
class FormFields:
    """One fact per declared role. The reader cannot shrink the set of fields."""

    customer: str
    fields: Mapping[str, NonEmptyExpect | InSetExpect | DelimitedPair]

    def __post_init__(self) -> None:
        if not self.fields:
            raise ValueError("empty_form_fields")
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return {key: value for key, value in self.fields.items() if not isinstance(value, DelimitedPair)}


@dataclass(frozen=True)
class FilledGrid:
    """Every coordinate is a distinct observation. Quantification applies to whole sheets."""

    customer: str
    role: str
    groups: tuple[tuple[str, range], ...]
    columns: range
    sheets: Literal["all", "any"]

    def __post_init__(self) -> None:
        rows = [r for _, group in self.groups for r in group]
        if not rows or not self.columns or len(rows) != len(set(rows)) or any(not group for _, group in self.groups):
            raise ValueError("distinct_grid_cells_required")

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return {}


@dataclass(frozen=True)
class EachCriterion:
    """Apply one frozen predicate to every occurrence selected from a table."""

    customer: str
    subjects: tuple[str, ...]
    predicate: BoundsCriterion | InSetExpect | NonEmptyExpect | DecimalPlaces | Marked | ContainsDigit | DelimitedPair
    field: str | None = None

    def declarations(self) -> Mapping[str, FieldCriterion]:
        if isinstance(self.predicate, (DecimalPlaces, Marked, ContainsDigit, DelimitedPair)):
            return {}
        return dict.fromkeys(self.fields, self.predicate)

    @property
    def fields(self) -> tuple[str, ...]:
        return tuple(f"{name} {self.field}" for name in self.subjects) if self.field else self.subjects


@dataclass(frozen=True)
class ExactlyOne:
    role: str
    selected: NonEmptyExpect


@dataclass(frozen=True)
class RowCondition:
    """Any matching field activates the row. The fields may themselves be mandatory."""

    fields: tuple[str, ...]
    matches: InSetExpect | NonEmptyExpect
    required: NonEmptyExpect | None = None


@dataclass(frozen=True)
class EachRow:
    """Check every selected row, optionally when any of its guard fields matches."""

    customer: str
    key: str
    fields: tuple[str, ...]
    predicate: InSetExpect | NonEmptyExpect | BoundsCriterion | DecimalPlaces | ExactlyOne
    when: RowCondition | None = None

    def __post_init__(self) -> None:
        if not self.fields or (self.when and not self.when.fields) or len(set(self.columns)) != len(self.columns):
            raise ValueError("distinct_row_operands_required")

    @property
    def columns(self) -> tuple[str, ...]:
        return self.key, *(self.when.fields if self.when else ()), *self.fields

    def declarations(self) -> Mapping[str, FieldCriterion]:
        declarations: dict[str, FieldCriterion] = {}
        if self.when and self.when.required:
            declarations.update(dict.fromkeys(self.when.fields, self.when.required))
        if not isinstance(self.predicate, (DecimalPlaces, ExactlyOne)):
            declarations.update(dict.fromkeys(self.fields, ConditionalCriterion(self.predicate) if self.when else self.predicate))
        return declarations


@dataclass(frozen=True)
class FilledRow:
    """Every selected column is required once any one of them has a value."""

    customer: str
    columns: tuple[str, ...]
    written: NonEmptyExpect

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return dict.fromkeys(self.columns, self.written)


@dataclass(frozen=True)
class RowChoice:
    """Use the observed discriminator on this row to select one of two frozen predicates."""

    customer: str
    key: str
    target: str
    written: NonEmptyExpect
    matches: InSetExpect
    then: tuple[InSetExpect, str]
    otherwise: tuple[InSetExpect, str]

    @property
    def columns(self) -> tuple[str, str]:
        return self.key, self.target

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return {self.target: (ConditionalCriterion(*self.then), ConditionalCriterion(*self.otherwise))}


@dataclass(frozen=True)
class RowPresence:
    """For each row, at least one alternative must be written when the condition holds."""

    customer: str
    fields: tuple[str, ...]
    when: tuple[str, NonEmptyExpect | InSetExpect] | None = None

    def __post_init__(self) -> None:
        if not self.fields or len(set(self.columns)) != len(self.columns):
            raise ValueError("distinct_row_operands_required")

    @property
    def columns(self) -> tuple[str, ...]:
        return (self.when[0], *self.fields) if self.when else self.fields

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return {}


@dataclass(frozen=True)
class RowDateOrder:
    customer: str
    key: str
    start: str
    end: str
    allow_same_day: bool

    @property
    def columns(self) -> tuple[str, ...]:
        return self.key, self.start, self.end

    def declarations(self) -> Mapping[str, FieldCriterion]:
        # A pair is checked together, never as independent scalar targets.
        return {}


@dataclass(frozen=True)
class RowFields:
    """Per-column requirements on every row with a written key."""

    customer: str
    key: str
    fields: Mapping[str, NonEmptyExpect | InSetExpect | DeadlineCriterion | FutureDatesExpect]

    def __post_init__(self) -> None:
        if not self.fields or self.key in self.fields:
            raise ValueError("distinct_row_operands_required")
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))

    @property
    def columns(self) -> tuple[str, ...]:
        return self.key, *self.fields

    def bind(self, audit_at: datetime) -> RowFields:
        return RowFields(self.customer, self.key, {role: value.bind(audit_at) if isinstance(value, DeadlineCriterion) else value for role, value in self.fields.items()})

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return {role: ConditionalCriterion(value) for role, value in self.fields.items()}


RowCriterion = EachRow | RowFields | RowDateOrder | RowPresence | FilledRow | RowChoice
TableCriterion = EachCriterion | RowCriterion | FilledGrid | FormFields | TriggeredColumn


@dataclass(frozen=True)
class BoundEach:
    criterion: TableCriterion
    select: Callable[[Original, str, TableCriterion], ClauseProof]

    def at(self, audit_at: datetime) -> BoundEach:
        return BoundEach(self.criterion.bind(audit_at), self.select) if isinstance(self.criterion, RowFields) else self

    def covers(self, doc: Original, rule: str, proof: ClauseProof) -> bool:
        expected = self.select(doc, rule, self.criterion)
        if proof.target_checks != expected.target_checks or proof.relation_checks or proof.composition or proof.fact_questions or proof.fact_evaluation:
            return False
        # HeaderGap and IncompleteTable guide extraction. Both are UnreadGap on the proof wire.
        if (proof.scope and proof.scope.model_dump()) != (expected.scope and expected.scope.model_dump()):
            return False
        # Review can supply a newly legible cell. Its checkpoint stays frozen.
        # Structural findings, including unread row keys, cannot be dropped or invented.
        cells = {c.location_key for c in expected.target_checks}
        ids = {c.point_id for c in expected.target_checks}

        def structural(outcome: PointOutcome) -> bool:
            if isinstance(outcome, Met):
                return not any(w.location_key in cells for w in outcome.witnesses)
            if isinstance(outcome, Undetermined) and isinstance(outcome.gap, UnreadGap):
                return outcome.gap.point_id not in ids
            return not (isinstance(outcome, Violated) and isinstance(outcome.defect, TargetDefect) and outcome.defect.point_id in ids)

        return Counter(filter(structural, proof.outcomes)) == Counter(filter(structural, expected.outcomes))


ClauseCriteria = Mapping[str, FieldCriterion] | BoundSearch | BoundEach
