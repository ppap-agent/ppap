"""Proofs of a clause verdict, with separate supplier defects and evidence gaps."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum, IntEnum, StrEnum
from itertools import product
from math import prod
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, Self

from pydantic import Field, JsonValue, StrictBool, StrictStr, TypeAdapter, ValidationError, ValidationInfo, field_validator, model_serializer, model_validator

from audit.clause_execution import record_checkpoint
from audit.engine.checkers.date_utils import deadline_values, normalize_excel_date
from audit.kinds import PpapDocumentType
from audit.models import Artifact, EvidenceSource, ExcelCell, ExcelRange, Locator, PdfPage, _Text
from audit.tools.compare import FieldLabel, compact, contains_match, fold_ascii_width, part_number_field, part_number_in_excerpt, split_tokens
from audit.tools.measurement_formula import BoundFormula, BoundOperands, MeasurementFormula
from audit.tools.pfmea_scores import PfmeaScoreFormula
from audit.tools.quantity_ir import same_spec_text
from audit.tools.row_calculation import Ratio, RoundedProduct

if TYPE_CHECKING:
    from audit.engine.checkers.psw_visual_evidence import PswPolicy
    from audit.kinds import PpapDocumentType
    from audit.tools.audit_ir import Read
    from audit.tools.binary import FileHeader
    from audit.tools.carrier_proofs import ColumnLayout, DetailTableLayout, GridLayout, KeyTableLayout, LabelLayout, NumberedLayout, ReportLayout, SectionLayout, WarrantLayout
    from audit.tools.signatures import FormLayout


MergeScope = Literal["clause", "file", "batch"]


class ReadFailure(Enum):
    """A technical gap in one planned read. The model cannot supply these states."""

    NOT_STARTED = "not_started"
    QUEUE_TIMEOUT = "queue_timeout"
    NOT_SENT = "not_sent"
    RECEIPT_UNKNOWN = "receipt_unknown"
    TIMEOUT = "timeout"
    FAILED = "failed"
    INVALID_OUTPUT = "invalid_output"
    TOKEN_LIMIT = "token_limit"
    OVERSIZE = "oversize"

    @classmethod
    def from_code(cls, code: str) -> ReadFailure:
        if code in {"request_timeout", "TimeoutError"}:
            return cls.TIMEOUT
        if code == "incomplete_cells":
            return cls.INVALID_OUTPUT
        try:
            return cls(code)
        except ValueError:
            return cls.FAILED

    @property
    def reason(self) -> str:
        return {
            self.NOT_STARTED: "该区域因单轮处理时限到达暂未完成自动取证",
            self.QUEUE_TIMEOUT: "该区域因并发排队超时暂未完成自动取证",
            self.NOT_SENT: "自动识读服务连接中断，该区域暂未完成取证",
            self.RECEIPT_UNKNOWN: "自动识读请求未收到确认回执，该区域暂未完成核实",
            self.TIMEOUT: "该区域版面复杂、识读超时，暂未完成自动核实",
            self.FAILED: "该区域自动识读中断，暂未完成核实",
            self.INVALID_OUTPUT: "该区域版面或字迹未能取得稳定一致的自动识读结果",
            self.TOKEN_LIMIT: "该区域内容密集，单次自动识读未覆盖全部明细",
            self.OVERSIZE: "该区域单页篇幅过大，超出单次自动识读范围",
        }[self]


class UnreadRegion(Artifact):
    count: int = Field(ge=1, strict=True)
    labels: tuple[_Text, ...]


class UnreadGap(Artifact):
    kind: Literal["unread_gap"] = "unread_gap"
    point_id: _Text
    merge_scope: MergeScope = "clause"
    group_key: _Text | None = Field(default=None, exclude_if=lambda value: value is None)
    scope_label: _Text
    reason: _Text
    sources: tuple[EvidenceSource, ...] = ()
    failure: ReadFailure | None = Field(default=None, exclude_if=lambda value: value is None)
    structural: bool = Field(default=False, exclude_if=lambda value: not value)
    region: UnreadRegion | None = Field(default=None, exclude_if=lambda value: value is None)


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
    # A disposition column can have a closed set of explicit negative marks.
    # Anything outside both sets still needs reading, including an empty field.
    rejected_tokens: tuple[_Text, ...] = Field(default=(), exclude_if=lambda tokens: not tokens)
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

    def evaluate(self, actual: str) -> bool | None:
        if self.exempts(actual):
            return None
        tokens = split_tokens(actual) if self.each_token else (actual,)
        if tokens and all(self._matches(token, self.allowed) for token in tokens):
            return True
        if self.rejected_tokens and not any(self._matches(token, self.rejected_tokens) for token in tokens):
            return None
        return False

    def is_violated_by(self, actual: str) -> bool:
        return self.evaluate(actual) is False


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


class NumericInterval(Artifact):
    """A quantity as written, including a one-sided or censored measurement."""

    unit: _Text
    lower: Decimal | None = Field(default=None, allow_inf_nan=False)
    upper: Decimal | None = Field(default=None, allow_inf_nan=False)
    lower_inclusive: bool = True
    upper_inclusive: bool = True

    @model_validator(mode="after")
    def nonempty_interval(self) -> Self:
        if self.lower is None and self.upper is None:
            raise ValueError("target_bound_required")
        if self.lower is not None and self.upper is not None and (self.lower > self.upper or self.lower == self.upper and not (self.lower_inclusive and self.upper_inclusive)):
            raise ValueError("target_bounds_empty")
        return self

    def holds(self, measured: NumericInterval) -> bool | None:
        """All possible readings inside, all outside, or insufficient precision."""
        if measured.unit != self.unit:
            return None
        lo, hi = self.lower, self.upper
        a, b = measured.lower, measured.upper
        if lo is not None and b is not None and (b < lo or b == lo and not (self.lower_inclusive and measured.upper_inclusive)):
            return False
        if hi is not None and a is not None and (a > hi or a == hi and not (self.upper_inclusive and measured.lower_inclusive)):
            return False
        if lo is not None and (a is None or a < lo or a == lo and measured.lower_inclusive and not self.lower_inclusive):
            return None
        if hi is not None and (b is None or b > hi or b == hi and measured.upper_inclusive and not self.upper_inclusive):
            return None
        return True


class BoundsCriterion(NumericInterval):
    kind: Literal["in_bounds"] = "in_bounds"
    allowed_tokens: tuple[str, ...] = ()
    require_number: bool = False
    integer_only: bool = False
    operands: BoundOperands | None = None

    @property
    def declaration(self) -> BoundsCriterion | BoundFormula:
        return self.operands.formula if self.operands is not None else self

    @model_validator(mode="after")
    def valid_interval(self) -> Self:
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
        return self.holds(NumericInterval(unit=self.unit, lower=amount, upper=amount))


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
    group_key: _Text | None = Field(default=None, exclude_if=lambda value: value is None)
    mode: Literal["missing", "wrong_part"]
    document: _Text
    part_number: _Text | None = None
    found_part_number: _Text | None = None
    checked_versions: tuple[_Text, ...] = ()
    sources: tuple[EvidenceSource, ...] = ()

    def identifies_part(self, original: str) -> bool:
        return part_number_in_excerpt(self.found_part_number, original)

    def binds_part_pair(self, target_version: str, originals: Mapping[EvidenceSource, str]) -> bool:
        """The frozen search scope and the two actual part fields serve different purposes."""
        matched = set()
        for source in self.sources:
            version = source.file_version_id
            part = self.part_number if version == target_version else self.found_part_number
            if version not in self.checked_versions or not part_number_in_excerpt(part, source.excerpt):
                continue
            field = part_number_field(source.locator, originals.get(source, source.excerpt))
            if part_number_in_excerpt(part, field):
                matched.add(version)
        return target_version in matched and len(matched) >= 2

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
    group_key: _Text | None = Field(default=None, exclude_if=lambda value: value is None)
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
        if isinstance(self.expect, (InSetExpect, BoundsCriterion)):
            return self.expect.evaluate(actual) is True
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
    """Ordered roles, target and optional baseline sides, and the clause's comparison."""

    left_role: str
    right_role: str
    target_side: Literal["left", "right"]
    comparison: ValueComparison
    merge_scope: MergeScope = "clause"
    authority_side: Literal["left", "right"] | None = None

    def __post_init__(self) -> None:
        if not self.left_role or not self.right_role or self.left_role == self.right_role or self.target_side not in ("left", "right"):
            raise ValueError("distinct_relation_roles_required")

    def accepts(self, relation: RelationCheckpoint, target_version: str) -> bool:
        target = relation.left_source if self.target_side == "left" else relation.right_source
        return target.file_version_id == target_version and (relation.left_role, relation.right_role, relation.comparison, relation.merge_scope, relation.authority_side) == (
            self.left_role,
            self.right_role,
            self.comparison,
            self.merge_scope,
            self.authority_side,
        )

    def checkpoint(self, point_id: str, field: str, *, left: Read[str], right: Read[str]) -> RelationCheckpoint:
        check = RelationCheckpoint(
            point_id=point_id,
            field=field,
            comparison=self.comparison,
            merge_scope=self.merge_scope,
            authority_side=self.authority_side,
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
    authority_side: Literal["left", "right"] | None = None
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
            return pair.point_id, pair.field, pair.comparison, pair.merge_scope, pair.authority_side, pair.left_role, pair.right_role, sites

        return binding(self) == binding(defect)

    def evaluate(self) -> bool | None:
        return self.comparison.matches(self.left_value, self.right_value)

    def violation(self, *, extra_sources: tuple[EvidenceSource, ...] = ()) -> ConflictDefect:
        return ConflictDefect(**self.model_dump(), extra_sources=extra_sources)


Checkpoint = TargetCheckpoint | RelationCheckpoint


class ConflictDefect(RelationCheckpoint):
    kind: Literal["conflict_defect"] = "conflict_defect"
    group_key: _Text | None = Field(default=None, exclude_if=lambda value: value is None)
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
    group_key: _Text | None = Field(default=None, exclude_if=lambda value: value is None)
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
    group_key: _Text | None = Field(default=None, exclude_if=lambda value: value is None)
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
    group_key: _Text | None = Field(default=None, exclude_if=lambda value: value is None)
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
                while f"{key}#{seen[key]}" in seen:
                    seen[key] += 1
                point_id = f"{key}#{seen[key]}"
                seen[point_id] = 1
                rename = {"point_id": point_id}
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


class OpticalField(Artifact):
    """One field observed at a visual source, independent of the clause verdict."""

    name: _Text
    value: StrictBool | StrictStr | None
    source: EvidenceSource


class TextReading(Artifact):
    """The selector fixes the operation and ordered input spans. Only the typed observations come from the model."""

    operation: _Text
    spans: dict[str, StrictStr] | StrictStr
    facts: dict[str, JsonValue]
    failure: ReadFailure | None = Field(default=None, exclude_if=lambda value: value is None)
    invalid_fields: tuple[str, ...] = Field(default=(), exclude_if=lambda items: not items)

    @model_validator(mode="after")
    def failed_fields_have_no_value(self) -> Self:
        if self.invalid_fields:
            if self.failure is not ReadFailure.INVALID_OUTPUT or any(self.facts.get(key) != {"state": "unknown"} for key in self.invalid_fields):
                raise ValueError("invalid_text_reading_fields")
        elif self.failure is not None and self.facts:
            raise ValueError("failed_text_reading_has_facts")
        return self


class GridMiss(Artifact):
    """Original span indices that never returned an observation at this scale."""

    dpi: int
    cells: tuple[int, ...] = Field(min_length=1)
    failure: ReadFailure


_GRID_MISSES = TypeAdapter(tuple[GridMiss, ...])


class ScanRecovery(EvidenceSource):
    """Which missed spans on this original page were independently confirmed. Omit for a fully reconciled page."""

    kind: Literal["visual"] = "visual"
    locator: PdfPage
    recovered_cells: tuple[int, ...] | None = Field(default=None, min_length=1, exclude_if=lambda cells: cells is None)


class ImageReading(Artifact):
    """The original selector owns the image positions and the output schema."""

    operation: _Text
    frames: tuple[EvidenceSource, ...] = Field(min_length=1)
    facts: dict[str, JsonValue]
    failure: ReadFailure | None = Field(default=None, exclude_if=lambda value: value is None)
    recovered_by_split: bool = Field(default=False, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def split_is_a_truncated_panel(self) -> Self:
        if self.recovered_by_split and (self.failure is not ReadFailure.TOKEN_LIMIT or self.facts or self.operation not in ("GridContext", "GridHeadings", "GridSurvey")):
            raise ValueError("invalid_split_recovery")
        return self


class TableHeader(Artifact):
    """A key heading observed outside the initial selection, never a claim of completeness."""

    file_version_id: _Text
    key: ExcelCell


def read_failures(readings: Iterable[TableHeader | TextReading | ImageReading], reconciled_scans: Iterable[ScanRecovery]) -> Iterable[ReadFailure]:
    """Only independent confirmation at the missed addresses clears a failed read."""
    recovered = {page.location_key: page.recovered_cells for page in reconciled_scans}
    for reading in readings:
        if isinstance(reading, TableHeader) or isinstance(reading, ImageReading) and reading.recovered_by_split:
            continue
        if isinstance(reading, ImageReading) and reading.operation == "scanned_table" and (missed := reading.facts.get("missed")):
            # The page failure is just the first failed request. Other tiles
            # can have different causes, including an unknown receipt.
            try:
                gaps = _GRID_MISSES.validate_python(missed)
            except ValidationError:
                yield ReadFailure.INVALID_OUTPUT
                continue
            cells = recovered.get(reading.frames[0].location_key, ())
            if cells is not None:
                confirmed = set(cells)
                yield from (gap.failure for gap in gaps if not confirmed.issuperset(gap.cells))
        elif reading.failure is not None:
            yield reading.failure


class ClauseProof(Artifact):
    table_headers: tuple[TableHeader, ...] = Field(default=(), exclude_if=lambda items: not items)
    image_readings: tuple[ImageReading, ...] = Field(default=(), exclude_if=lambda items: not items)
    reconciled_scans: tuple[ScanRecovery, ...] = Field(default=(), exclude_if=lambda items: not items)
    text_readings: tuple[TextReading, ...] = Field(default=(), exclude_if=lambda items: not items)
    optical_fields: tuple[OpticalField, ...] = Field(default=(), exclude_if=lambda fields: not fields)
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

    @classmethod
    def from_points(
        cls,
        outcomes: Iterable[PointOutcome],
        sources: Iterable[EvidenceSource],
        *,
        notes: Iterable[str] = (),
        questions: tuple[FactQuestion, ...] = (),
        target_checks: tuple[TargetCheckpoint, ...] = (),
        relation_checks: tuple[RelationCheckpoint, ...] = (),
    ) -> Self:
        """One check per enumerated point. Several citations can support the same check."""
        points = distinct_points(outcomes)
        checked = sum(not isinstance(point, Undetermined) for point in points)
        return cls(
            outcomes=points,
            notes=tuple(dict.fromkeys(note for note in notes if note)),
            fact_questions=questions,
            scope=ReadScope(total=len(points), checked=checked, searched_sources=tuple(sources)),
            target_checks=target_checks,
            relation_checks=relation_checks,
        )

    @field_validator("scope")
    @classmethod
    def include_unread_points(cls, scope: ReadScope | None, info: ValidationInfo) -> ReadScope | None:
        if scope is None:
            return None
        from audit.tools.unread_regions import sources_cover

        existing = scope.unread
        existing_ids = {gap.point_id for gap in existing}
        existing_sources = tuple(outer for prior in existing for outer in prior.sources)
        has_fact_obligations = bool(info.data.get("fact_questions")) or info.data.get("fact_evaluation") is not None

        def covered(gap: UnreadGap) -> bool:
            if gap.point_id in existing_ids:
                return True
            if has_fact_obligations or not gap.sources:
                return False
            return all(sources_cover(existing_sources, inner) for inner in gap.sources)

        outcomes = tuple(info.data.get("outcomes", ()))
        gaps = (point.gap for point in outcomes if isinstance(point, Undetermined) and isinstance(point.gap, UnreadGap) and not covered(point.gap))
        unread = tuple(dict.fromkeys((*existing, *gaps)))
        added = len(unread) - len(existing)
        if not added:
            return scope
        updates: dict[str, Any] = {"unread": unread}
        if scope.checked > 0 and scope.total - scope.checked < len(unread):
            if outcomes and all(isinstance(point, Undetermined) for point in outcomes):
                updates["checked"] = 0
            elif scope.total >= len(unread):
                updates["checked"] = scope.total - len(unread)
            else:
                updates["checked"] = max(0, scope.checked - added)
        return scope.model_copy(update=updates)

    def with_unread_points(self, outcomes: tuple[PointOutcome, ...]) -> Self:
        """A failed transcription can invalidate a previously observed point and its coverage."""
        if outcomes == self.outcomes:
            return self
        data = dict(self)
        if self.scope is not None:
            prior_unread = sum(isinstance(point, Undetermined) for point in self.outcomes)
            next_unread = sum(isinstance(point, Undetermined) for point in outcomes)
            if outcomes and all(isinstance(point, Undetermined) for point in outcomes):
                data["scope"] = self.scope.model_copy(update={"checked": 0})
            elif next_unread > prior_unread and self.scope.checked > 0:
                data["scope"] = self.scope.model_copy(update={"checked": max(0, self.scope.checked - (next_unread - prior_unread))})
        return self.model_validate({**data, "outcomes": outcomes})

    @property
    def execution_gap(self) -> str | None:
        """The original failure remains recorded even if all missed cells were separately verified."""
        failures = read_failures((*self.text_readings, *self.image_readings), self.reconciled_scans)
        reasons = dict.fromkeys(failure.reason for failure in failures)
        return "；".join(reasons) or None

    @property
    def status(self) -> Literal["PASS", "NG", "UNABLE", "NA", "ERR"]:
        if not self.outcomes:
            return "ERR"
        if any(isinstance(outcome, Violated) for outcome in self.outcomes):
            return "NG"
        if self.execution_gap or self.fact_questions or self.fact_evaluation is not None or any(isinstance(outcome, Undetermined) for outcome in self.outcomes):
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
            unread = tuple(gap for gap in scope.unread if gap.point_id not in resolved)
            checked = scope.checked
            # Some scopes count one unchecked item per explicit gap.
            if scope.total - checked == len(scope.unread):
                checked += len(scope.unread) - len(unread)
            scope = scope.model_copy(update={"unread": unread, "checked": checked})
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
                # The execution attaches its observations once, above the composed branches.
                "table_headers": self.table_headers,
                "image_readings": self.image_readings,
                "reconciled_scans": self.reconciled_scans,
                "text_readings": self.text_readings,
                "optical_fields": self.optical_fields,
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

    def _cited_scope_gaps(self) -> tuple[UnreadGap, ...]:
        if self.scope is None or not self.scope.unread:
            return ()
        from audit.tools.unread_regions import redundant_scope_gaps

        redundant = redundant_scope_gaps(self)
        return tuple(gap for gap in self.scope.unread if gap not in redundant)

    def cited_sources(self) -> tuple[EvidenceSource, ...]:
        sources = (source for outcome in self.outcomes for source in outcome_sources(outcome))
        searched = self.scope.searched_sources if self.scope is not None else ()
        scope_gaps = (source for gap in self._cited_scope_gaps() for source in gap.sources)
        return tuple(dict.fromkeys((*sources, *self._comparison_sources(), *searched, *scope_gaps)))

    def displayed_error_sources(self) -> set[EvidenceSource]:
        """An exact Excel error can document a search, unread field or defect, never a measured value."""
        error_sources = {s for s in _scope_sources(self.scope) if isinstance(s.locator, ExcelCell) and s.excerpt}
        other = set(self._comparison_sources())
        for outcome in self.outcomes:
            if (isinstance(outcome, Violated) and isinstance(outcome.defect, ScopeDefect)) or (isinstance(outcome, Undetermined) and isinstance(outcome.gap, UnreadGap)):
                error_sources.update(s for s in outcome_sources(outcome) if isinstance(s.locator, ExcelCell) and s.excerpt)
                continue
            if isinstance(outcome, Violated) and isinstance(point := outcome.defect, TargetDefect):
                expect = point.expect
                blank = isinstance(expect, NonEmptyExpect) and point.actual in expect.blank_tokens
                invalid_number = isinstance(expect, InBoundsExpect) and expect.require_number and expect.value is None
                if point.inline_label is None and point.actual == point.source.excerpt and (blank or invalid_number):
                    error_sources.add(point.source)
                    other.update(point.unit_sources)
                    continue
            other.update(outcome_sources(outcome))
        return error_sources - other

    def unread_locations(self) -> set[EvidenceSource]:
        """An unread fact or a search window locates an area without asserting its contents."""
        unresolved = {s for p in self.proof_points() if isinstance(p, UnreadGap) for s in p.sources if not s.excerpt.strip()}
        if self.scope is not None:
            # Finding a witness inside a search window does not require reading unrelated cells.
            # A range also used as a witness or a counterexample must still be readable.
            unresolved.update(s for s in self.scope.searched_sources if isinstance(s.locator, (ExcelCell, ExcelRange)) and not s.excerpt.strip())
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
            for gap in self._cited_scope_gaps():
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
        unresolved: list[PointOutcome] = [outcome for outcome in self.outcomes if isinstance(outcome, (Violated, Undetermined))]
        if unresolved:
            unresolved.extend(outcome for outcome in self.outcomes if isinstance(outcome, NotApplicable))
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
    # Each alternative has a counterexample. Keep the limits of the readings without reopening the choice.
    notes = tuple(dict.fromkeys(note for alternative in alternatives for note in alternative.notes))
    return ClauseProof(outcomes=(Violated(defect=defect),), scope=merged, notes=notes)


@dataclass(frozen=True)
class SearchHit:
    sources: tuple[EvidenceSource, ...]
    description: str


@dataclass(frozen=True)
class ClosedSearch:
    regions: tuple[EvidenceSource, ...]
    observation: str
    description: str = ""

    def __post_init__(self) -> None:
        if not self.regions:
            raise ValueError("missing_search_regions")


SearchResult = SearchHit | ClosedSearch | tuple[UnreadGap, ...]


@dataclass(frozen=True)
class SearchFacts:
    results: Mapping[str, SearchResult]
    scope: ReadScope | None = None


@dataclass(frozen=True)
class SearchRole:
    point_id: str
    rule_quote: str
    requirement: str


@dataclass(frozen=True)
class FileFormat:
    """A header shorter than the rule requires cannot establish the encoding."""

    minimum_bytes: int
    encodings: frozenset[str]
    incomplete: SearchRole
    unsupported: SearchRole

    def prove(self, header: FileHeader, name: str) -> ClauseProof:
        sources = (header.source,)
        scope = ReadScope(total=1, checked=1, searched_sources=sources)
        if header.size < self.minimum_bytes:
            role = self.incomplete
            reason = f"文件{name}为{header.size}字节，文件头不足{self.minimum_bytes}字节，无法判型"
        elif header.format in self.encodings:
            return ClauseProof(outcomes=(Met(witnesses=sources, summary=f"文件{name}的文件头为{header.format}格式，符合条文要求"),), scope=scope)
        else:
            role = self.unsupported
            reason = f"文件{name}的文件头为{header.description}，不属条文允许的格式"
            if header.embedded:
                reason += f"，该容器内含{header.embedded}个图像对象"
        defect = ScopeDefect(point_id=role.point_id, requirement=role.requirement, observation=reason, rule_quote=role.rule_quote, scope=scope, sources=sources)
        return ClauseProof(outcomes=(Violated(defect=defect),), scope=scope)


@dataclass(frozen=True)
class SearchCriterion:
    """Each role needs a witness, its own completed negative search or an explicit gap."""

    roles: Mapping[str, SearchRole]
    one_of: SearchRole | None = None
    numbered: bool = False

    def __post_init__(self) -> None:
        if not self.roles or len({r.point_id for r in self.roles.values()}) != len(self.roles):
            raise ValueError("distinct_search_roles_required")
        object.__setattr__(self, "roles", MappingProxyType(dict(self.roles)))

    @classmethod
    def group(cls, prefix: str, quote: str, requirements: Mapping[str, str], *, numbered: bool = False) -> Self:
        return cls({key: SearchRole(f"{prefix}:{key}", quote, label) for key, label in requirements.items()}, numbered=numbered)

    def matches_rule(self, rule: str) -> bool:
        if any(role.rule_quote not in rule for role in self.roles.values()) or (self.one_of and self.one_of.rule_quote not in rule):
            return False
        if self.numbered:
            # Numbered headings are the domain. Their explanatory examples are not additional roles.
            headings = re.findall(r"(?m)^[ \t]*[0-9]+[.、][ \t]*([^（(\n]+)", rule)
            return tuple(heading.strip() for heading in headings) == tuple(self.roles)
        return True

    def prove(self, facts: SearchFacts) -> ClauseProof:
        if facts.results.keys() != self.roles.keys():
            raise ValueError("unaccounted_search_requirement")
        proofs = [self._role(role, facts.results[key]) for key, role in self.roles.items()]
        if self.one_of:
            return proof_any(*proofs, point_id=self.one_of.point_id, requirement=self.one_of.requirement, rule_quote=self.one_of.rule_quote, scope=facts.scope)
        outcomes = tuple(dict.fromkeys(item for proof in proofs for item in proof.outcomes))
        notes = tuple(dict.fromkeys(note for proof in proofs for note in proof.notes))
        return ClauseProof(outcomes=outcomes, notes=notes)

    @staticmethod
    def _role(role: SearchRole, result: SearchResult) -> ClauseProof:
        if isinstance(result, SearchHit):
            return ClauseProof(outcomes=(Met(point_id=role.point_id, witnesses=result.sources, summary=result.description),))
        if isinstance(result, ClosedSearch):
            scope = ReadScope(total=len(result.regions), checked=len(result.regions), searched_sources=result.regions)
            defect = ScopeDefect(point_id=role.point_id, rule_quote=role.rule_quote, requirement=role.requirement, observation=result.observation, sources=result.regions, scope=scope)
            return ClauseProof(outcomes=(Violated(defect=defect),), notes=(result.description,) if result.description else ())
        if not result:
            raise ValueError("missing_search_gap")
        return ClauseProof(outcomes=tuple(Undetermined(gap=gap) for gap in result))


@dataclass(frozen=True)
class OperationCoverage:
    """Every PFD operation must occur in the target, or match the marked operations in both directions."""

    customer: str
    target: Literal["控制计划", "PFMEA"]
    marks: tuple[frozenset[str], frozenset[str]] | None = None

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return {self.target: (part_identity_criterion(self.target, "过程流程图"),)}


class WarrantCheck(IntEnum):
    COMPANY_SEAL = 3
    SIGNATURE_AND_SEAL = 5
    SUBMISSION_REASON = 7
    DISPOSITION_AND_RESULTS = 8
    APPROVAL_DATE = 9
    APPROVAL_COMMENTS = 10


@dataclass(frozen=True)
class Warrant:
    policy: PswPolicy
    requirement: WarrantCheck

    @property
    def customer(self) -> str:
        return self.policy.customer


@dataclass(frozen=True)
class ReportSeal:
    customer: str
    description: str


@dataclass(frozen=True)
class ManualComparison:
    customer: str
    target_fields: tuple[str, ...]
    flow_fields: tuple[str, ...]
    question: str
    rule_quote: str


@dataclass(frozen=True)
class SingleMark:
    customer: str
    label: str
    marks: str

    def accepts(self, text: str) -> bool:
        return sum(char in self.marks for char in text) == 1


@dataclass(frozen=True)
class PhasePictures:
    customer: str
    phases: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class FixtureList:
    customer: str
    stop_after_empty: int | None
    require_numbered_row: bool


@dataclass(frozen=True)
class AttachmentConclusion:
    customer: str
    mark: Literal["adjacent", "same_cell"]

    def triggered(self, text: str) -> bool:
        words = ("不合格", "未完成", "非完成")
        checks = "√✔☑✅"
        if self.mark == "same_cell":
            return any(word in text for word in words) and any(mark in text for mark in checks)
        compact = "".join(text.split())
        return any(mark + word in compact or any(word + sep + mark in compact for sep in ("", "(", "（")) for word in words for mark in checks)


@dataclass(frozen=True)
class FollowingStep:
    customer: str
    field: str
    trigger: tuple[str, ...]
    required: tuple[str, ...]

    def needs_next(self, name: str) -> bool:
        return any(word in name for word in self.trigger) and not self.satisfied(name)

    def satisfied(self, name: str) -> bool:
        return any(word in name for word in self.required)


@dataclass(frozen=True)
class StageSelection:
    customer: str
    stage: Literal["production"]
    max_distance: int


@dataclass(frozen=True)
class PfmeaCoverage:
    customer: str
    compare: Literal["classification", "measures"]


@dataclass(frozen=True)
class ListCoverage:
    customer: str
    target: Literal["控制计划", "流程图"]
    comparison: RelationCriterion | None = None


@dataclass(frozen=True)
class PhaseEvidence:
    customer: str
    criterion: SearchCriterion


TableSearch = FollowingStep | StageSelection | PfmeaCoverage | ListCoverage | ManualComparison
ObservedSearch = TableSearch | PhaseEvidence | ReportSeal | SingleMark | PhasePictures | FixtureList | AttachmentConclusion


@dataclass(frozen=True)
class ReportLimits:
    fields: Mapping[str, BoundsCriterion]

    def __post_init__(self) -> None:
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))


@dataclass(frozen=True)
class ProcessLimits(ReportLimits):
    count_term: str

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.fields.keys() != {"读数次数", "Cpk"}:
            raise ValueError("process_limits_require_sample_count_and_cpk")
        terms = ("不少于", "至少") if self.fields["读数次数"].lower_inclusive else ("大于",)
        if self.count_term not in terms:
            raise ValueError("inconsistent_sample_count_boundary")


@dataclass(frozen=True)
class PerformanceLimit(ReportLimits):
    reminder_count: int

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.fields.keys() != {"Ppk"}:
            raise ValueError("performance_requires_ppk")


@dataclass(frozen=True)
class ResultsOrPlan:
    cpk: BoundsCriterion
    ppk: BoundsCriterion
    alternatives: ClassVar[tuple[str, ...]] = ("plan", "note")

    def __post_init__(self) -> None:
        for field, bound in self.targets:
            inclusive = bound.lower_inclusive if field == "Cpk" else True
            if bound.lower is None or bound != BoundsCriterion(unit="无量纲", lower=bound.lower, lower_inclusive=inclusive, require_number=True):
                raise ValueError("invalid_default_capability_limit")

    @property
    def targets(self) -> tuple[tuple[str, BoundsCriterion], ...]:
        return (("Cpk", self.cpk), ("Ppk", self.ppk))

    @property
    def default_limits(self) -> str:
        return "、".join(f"{key} {'≥' if bound.lower_inclusive else '>'} {bound.lower}" for key, bound in self.targets)


@dataclass(frozen=True)
class DirectoryCoverage:
    records: Literal["special", "process"]
    quote: str


@dataclass(frozen=True)
class DrawingCoverage:
    document_types: tuple[str, ...]
    metrics: tuple[str, ...]
    comparison: RelationCriterion = RelationCriterion(left_role="图纸", right_role="研究页", target_side="right", authority_side="left", comparison=ValueComparison.TEXT)


@dataclass(frozen=True)
class PlanCoverage:
    fields: Mapping[str, str]
    control_plan: str

    def __post_init__(self) -> None:
        if self.fields.keys() != {"零件号", "特性名称", "量具名称", "量具编号", "计划分析类型"}:
            raise ValueError("incomplete_gauge_plan_roles")
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))


@dataclass(frozen=True)
class StudyCoverage:
    fields: Mapping[str, ConditionalCriterion]

    def __post_init__(self) -> None:
        required = {"%GRR", "无需批准的%GRR", "ndc", "%GRR（百分比单元格原值）", "无需批准的%GRR（百分比单元格原值）"}
        if not isinstance(self, FeatureStudies):
            required.update(("Kappa", "总体 Kappa"))
        if self.fields.keys() != required:
            raise ValueError("incomplete_study_limits")
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))

    def bound(self, role: str) -> BoundsCriterion:
        limit = self.fields[role].criterion
        if not isinstance(limit, BoundsCriterion):
            raise TypeError("expected_study_limit")
        return limit


@dataclass(frozen=True)
class FeatureStudies(StudyCoverage):
    plan: str
    control: str
    alternatives: tuple[str, ...]


@dataclass(frozen=True)
class PlanStudy:
    source: str


@dataclass(frozen=True)
class OutgoingStudy:
    source: str


@dataclass(frozen=True)
class ApprovalRoute:
    vetoes: tuple[str, ...]
    signers: tuple[str, ...]


@dataclass(frozen=True)
class SubmissionIdentity:
    required: tuple[tuple[str, str], ...]
    exclusive: tuple[str, str]
    weight: tuple[str, str]
    when_present: tuple[tuple[str, str], ...]
    explanation: tuple[str, str]
    initial_submission: tuple[str, str]


@dataclass(frozen=True)
class SubmissionParties:
    supplier: tuple[str, str]
    supplier_name: tuple[str, str]
    customer_area: tuple[str, str]
    required: tuple[tuple[str, str], ...]
    exclusive: tuple[str, str]
    declaration: tuple[str, str]


@dataclass(frozen=True)
class Endorsement:
    signature: tuple[str, str]
    seal: tuple[str, str]
    advisory: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class SubmissionReasons:
    field: tuple[str, str]
    other: tuple[str, str]


@dataclass(frozen=True)
class SubmissionLevel:
    field: tuple[str, str]


@dataclass(frozen=True)
class WarrantResults:
    area: tuple[str, str]
    conclusion: tuple[str, str]
    results: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class PartIdentity:
    counterpart: PpapDocumentType
    number: tuple[str, str]
    name: tuple[str, str]


@dataclass(frozen=True)
class SampleColumns:
    report: str
    multiple: int
    approvals: tuple[str, ...]
    names: tuple[str, ...]

    @property
    def count_quote(self) -> str:
        return f"{self.report}中“实测值”的列数必须为 {self.multiple} 或 {self.multiple} 的倍数"


@dataclass(frozen=True)
class ReportResults:
    reports: tuple[str, ...]
    exemptible: tuple[str, ...]
    exemptions: tuple[str, ...]
    accepted: frozenset[str]
    rejected: frozenset[str]


@dataclass(frozen=True)
class ReportSignatures:
    reports: tuple[str, ...]
    exemptible: tuple[str, ...]
    exemptions: tuple[str, ...]


@dataclass(frozen=True)
class IndexedDrawing:
    aliases: tuple[str, ...]
    comparison: RelationCriterion
    report: str


@dataclass(frozen=True)
class SignedForm:
    title: str
    roles: tuple[str, ...]
    seal_role: str
    form_number: str
    revision: int
    minimum: int
    maximum_percent: int

    def __post_init__(self) -> None:
        if len(self.roles) != 4 or len(set(map(compact, self.roles))) != 4 or self.seal_role not in self.roles:
            raise ValueError("invalid_signature_roles")
        if self.minimum < 1 or self.maximum_percent < 0:
            raise ValueError("invalid_measurement_requirement")

    @property
    def signoff_quote(self) -> str:
        labels = "".join(f"“{role}”" for role in self.roles)
        return f"文件必须包含{self.title}；该报告底部必须有{labels}四个字段，且四个对应区域均有签字。缺报告、缺字段或任一签字缺失均不通过。"

    @property
    def imprint_quote(self) -> str:
        return f"{self.seal_role}侧签署区除签字外还须加盖{self.seal_role}有效印章。"

    @property
    def form(self) -> str:
        return f"F-PU-{self.form_number} V{self.revision:02d}"

    @property
    def sample_quote(self) -> str:
        return (
            f"使用联电 {self.form} 测量对比表式时，双方须对同一批约定的零件、同一尺寸逐件记录实测值。"
            f"双方各至少测量 {self.minimum} 件，每件的每个约定尺寸均须填写双方实测值，已确认的少测或漏填列为缺测。"
        )

    def matches_rule(self, rule: str) -> bool:
        return rule.strip() == (
            f"{self.signoff_quote}\n\n{self.imprint_quote}\n\n{self.sample_quote}\n\n"
            f"列出每一对非零差异的双方实测值、绝对差、偏差率及位置，勾选接受时仍须列出。偏差率大于 {self.maximum_percent}% 时，标明超限并提示双方共同查因。恰为 {self.maximum_percent}% 不算超限。"
            "测量差异超限本身不判尺寸超公差，也不单凭此项判不通过。\n\n"
            "判定细则\n\n- 偏差率为同件同尺寸双方实测值之差的绝对值除以公差带宽度，以百分数表示。按未舍入的数值与限值比较。"
            "\n- 缺测时不采用公式显示的零值。无法配对或公差带宽度不能确定、非正时，列明原因及仍可核实的读数和差值，偏差率待核实。"
        )


@dataclass(frozen=True)
class Accreditation:
    deadline: tuple[str, ...]
    reports: tuple[str, ...]
    marks: Mapping[str, str]


@dataclass(frozen=True)
class RequiredColumns:
    header: tuple[tuple[str, tuple[str, ...]], ...]
    record: tuple[tuple[str, tuple[str, ...]], ...]


@dataclass(frozen=True)
class RequiredSignatures:
    mandatory: tuple[str, ...]
    when_present: tuple[str, ...]


@dataclass(frozen=True)
class DrawingIdentity:
    project: tuple[str, ...]
    number: tuple[str, ...]
    name: tuple[str, ...]
    drawings: tuple[str, ...]
    comparison: RelationCriterion = RelationCriterion(left_role="材料清单", right_role="候选图纸", target_side="left", authority_side="right", comparison=ValueComparison.TEXT)


@dataclass(frozen=True)
class ProcessTrace:
    number: tuple[str, ...]
    charts: tuple[str, ...]


@dataclass(frozen=True)
class RiskScores:
    # The AP lookup and product domain share one fixed integer scale.
    scale: ClassVar[range] = range(1, 11)
    bounds: ClassVar[BoundsCriterion] = BoundsCriterion(unit="分", lower=Decimal(scale[0]), upper=Decimal(scale[-1]), integer_only=True, require_number=True)
    safety_min: int
    cosmetic: tuple[int, int]
    absent_control_max: int
    physical_control_min: int
    lock_required_at: int
    manual_sample_max: int
    automatic_min: int
    detection_review_below: int
    action_severity: int
    high_rpn_above: int
    roles: ClassVar[Mapping[str, str]] = MappingProxyType({"严重度": "S", "频度": "O", "探测度": "D"})
    same_conditions: ClassVar[tuple[str, ...]] = ("失效模式", "预防控制", "探测控制")

    @property
    def quotes(self) -> dict[str, str]:
        low, high = self.cosmetic
        return {
            "1": f"均为 {self.bounds.lower}～{self.bounds.upper} 的整数且不得为空",
            "2": f"安全或法规后果为 {self.safety_min}～{self.bounds.upper}，仅轻微外观后果为 {low}～{high}",
            "3": f"无预防控制或仅人工指导书却 O≤{self.absent_control_max}、或有物理防错却 O≥{self.physical_control_min} 的，判不通过",
            "锁止": f"无物理防错（Poka-Yoke）或全自动锁死措施而把 S ≥ {self.lock_required_at} 项的 O 压到 {self.bounds.lower} 的",
            "4": f"人工抽检却 D≤{self.manual_sample_max}、自动防错却 D≥{self.automatic_min}、无探测措施却 D<{self.bounds.upper} 判不通过",
            "5": "相同失效模式及相同控制条件下 S/O/D 评分应一致",
            "6": "每一失效原因行的初始 S、O、D 三列均须有取值，空白或占位词均不通过",
            "7": "RPN 须等于 S×O×D；以 AP 替代 RPN 的表，AP 须等于该 S/O/D 对应的行动优先级查表值",
            "高风险": f"初始 S ≥ {self.action_severity}，或行动优先级 AP = H（旧版按 RPN 分级的，即高风险）时，第 6 步的建议措施、责任人与目标完成日期均须有实质内容",
            "分级": f"RPN＞{self.high_rpn_above} 为高风险，50＜RPN≤{self.high_rpn_above} 为中风险",
            "提示": f"D 低于 {self.detection_review_below} 的，提醒",
            "中间带": f"无预防控制、O 落在 {self.absent_control_max + 1}~{self.physical_control_min - 1} 中间带",
            "遮挡": "未填字的空心方框 □ 与黑色涂抹遮挡块同样按未填处理",
            "组合": "七项全部满足才通过",
            "措施后": f"改进后 S′/O′/D′ 须完整取 {self.bounds.lower}～{self.bounds.upper} 整数，且改进后风险不得高于初始风险",
        }

    @staticmethod
    def equation(columns: Mapping[str, int]) -> Literal["RPN", "AP"] | None:
        """AP substitutes for a missing product column in the arithmetic check."""
        return "RPN" if "RPN" in columns else "AP" if "AP" in columns else None

    @staticmethod
    def grading(columns: Mapping[str, int]) -> Literal["RPN", "AP"] | None:
        """Only a form without AP uses the numeric risk scale to require action."""
        return "AP" if "AP" in columns else "RPN" if "RPN" in columns else None

    def requires_action(self, *, severity: int | None = None, rpn: int | None = None, ap: str | None = None) -> bool:
        return (severity is not None and severity >= self.action_severity) or (rpn is not None and rpn > self.high_rpn_above) or ap == "H"

    def partial_product(self, rpn: int, known: Mapping[str, int]) -> Literal["impossible", "action_if_equal"] | None:
        """What follows in every legal completion? A completion is never an observed score."""
        domains = [(known[role],) if role in known else self.scale for role in self.roles]
        possible = False
        for scores in product(*domains):
            if prod(scores) != rpn:
                continue
            if "严重度" in known or not self.requires_action(severity=scores[0]):
                return None
            possible = True
        return "action_if_equal" if possible else "impossible"


@dataclass(frozen=True)
class FeatureLists:
    documents: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.documents:
            raise ValueError("feature_list_source_required")


@dataclass(frozen=True)
class PlanFeatures:
    document: str


@dataclass(frozen=True)
class OperationSources:
    aliases: tuple[str, ...]


@dataclass(frozen=True)
class StageTrace:
    stages: tuple[tuple[str, tuple[str, ...]], ...]
    carriers: tuple[str, ...]
    specification: str

    def stage(self, text: str) -> str | None:
        return next((stage for stage, words in self.stages if any(word in text for word in words)), None)


@dataclass(frozen=True)
class ProductionPlan:
    stage: Literal["production"]
    stamp: Literal["controlled_stamp"]


@dataclass(frozen=True)
class CapabilityControl:
    names: tuple[str, ...]
    fields: tuple[str, ...]
    methods: tuple[str, ...]


@dataclass(frozen=True)
class RevisionHistory:
    header: tuple[tuple[str, tuple[str, ...]], ...]
    drawings: tuple[str, ...]
    blanks: frozenset[str]


@dataclass(frozen=True)
class PlanCounterparts:
    subject: Literal["operations", "features"]
    required: tuple[str, str, str]
    identity: tuple[RelationCriterion, ...]


@dataclass(frozen=True)
class OutgoingInspection:
    operations: tuple[str, ...]
    identity: RelationCriterion


@dataclass(frozen=True)
class AuditTests:
    features: tuple[str, ...]
    controls: tuple[str, ...]
    identity: RelationCriterion


@dataclass(frozen=True)
class SpcDimensions:
    columns: tuple[str, ...] = ("name", "specification", "cpk")


@dataclass(frozen=True)
class DrawingFeatures:
    columns: tuple[str, ...] = ("name", "specification")


@dataclass(frozen=True)
class SamplingPlan:
    plan: str
    blanks: frozenset[str]


@dataclass(frozen=True)
class PackagingContent:
    sections: tuple[str, ...]
    signers: tuple[str, ...]
    content_quote: str
    sign_quote: str

    def matches_rule(self, rule: str) -> bool:
        labels = tuple(re.findall(r"“([^”]+)”", self.content_quote))
        roles = tuple(self.sign_quote.removeprefix("代表供应商的").partition("签署栏")[0].split("、"))
        return self.content_quote in rule and self.sign_quote in rule and labels == ("包装方案", *self.sections) and roles == self.signers


@dataclass(frozen=True)
class MaterialSources:
    drawings: tuple[str, ...]
    reports: tuple[str, ...]


@dataclass(frozen=True)
class FormColumns:
    form: str
    columns: tuple[str, ...]


@dataclass(frozen=True)
class DeliveryRecord:
    form: str
    changes: str
    columns: tuple[str, ...]
    required: NonEmptyExpect
    condition: str

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return dict.fromkeys(self.columns, ConditionalCriterion(self.required, self.condition))


@dataclass(frozen=True)
class SignedHeader:
    fields: tuple[str, ...]
    signatures: Mapping[str, str]
    customer_signature: str


@dataclass(frozen=True)
class FeatureRecords:
    fields: tuple[tuple[str, tuple[str, ...]], ...]
    ordinary: frozenset[str]


@dataclass(frozen=True)
class FeatureMatching:
    names: tuple[str, ...]
    ordinary: frozenset[str]
    levels: Mapping[str, str]
    direction: Literal["both", "into_list", "from_list"]
    exempt_unmatched_process: bool
    comparisons: tuple[RelationCriterion, ...] = (
        RelationCriterion(left_role="图纸", right_role="清单", target_side="right", authority_side="left", comparison=ValueComparison.TEXT),
        RelationCriterion(left_role="PGQP1", right_role="清单", target_side="right", authority_side="left", comparison=ValueComparison.TEXT),
    )

    def __post_init__(self) -> None:
        if self.direction not in ("both", "into_list", "from_list"):
            raise ValueError("missing_feature_coverage_direction")
        if self.exempt_unmatched_process and self.direction == "into_list":
            raise ValueError("process_exemption_requires_list_coverage")

    @property
    def each_reference_in_list(self) -> str | None:
        if self.direction == "both":
            return "覆盖按双向认定：图纸或 PGQP1 中被标为特殊特性的每一项，清单中须有对应行；"
        return "图纸或 PGQP1 的每项特殊特性均须在清单中有对应行。" if self.direction == "into_list" else None

    @property
    def each_list_item_in_any_reference(self) -> str | None:
        if self.direction == "both":
            return "清单中的每一项特殊特性，也须能在图纸或 PGQP1 中找到对应特殊特性，仅作过程参考、在图纸和 PGQP1 中都不是特殊特性的普通行不参加覆盖比较。"
        return "清单每项特殊特性须在图纸或 PGQP1 中至少一处有对应。" if self.direction == "from_list" else None


@dataclass(frozen=True)
class OrderSignatures:
    imprint_quote: str
    signoff_quote: str

    def matches_rule(self, rule: str) -> bool:
        return self.imprint_quote in rule and self.signoff_quote in rule


@dataclass(frozen=True)
class TrialApproval:
    areas: tuple[str, ...]
    routing: tuple[str, ...]
    choices: tuple[tuple[str, str, str], ...]
    roles: tuple[str, ...]
    minimum: int
    baselines: tuple[str, ...]


@dataclass(frozen=True)
class FeatureLegend:
    columns: tuple[str, ...]
    mark: re.Pattern[str]
    legend: re.Pattern[str]


@dataclass(frozen=True)
class InspectionSymbols:
    integrated: re.Pattern[str]
    inspection: str


@dataclass(frozen=True)
class ControlledImprint:
    field: Literal["controlled_stamp"]


@dataclass(frozen=True)
class TraceableAreas:
    areas: tuple[tuple[str, tuple[str, ...]], ...]
    marks: Mapping[str, str]
    table_quote: str
    content_quote: str
    sign_quote: str

    def matches_rule(self, rule: str) -> bool:
        labels = tuple(re.findall(r"“([^”]+)”", self.table_quote))
        return (
            all(q and q in rule for q in (self.table_quote, self.content_quote, self.sign_quote))
            and labels == ("供应商零件追溯", *(name for name, _ in self.areas))
            and self.marks.keys() == {"supplier_signature", "supplier_seal"}
        )


@dataclass(frozen=True)
class RequiredSearch:
    domain: Literal["history", "resources", "marks", "nodes"]
    criterion: SearchCriterion


@dataclass(frozen=True)
class GaugeCapability(ReportLimits):
    def __post_init__(self) -> None:
        super().__post_init__()
        if self.fields.keys() != {"Cg", "Cgk"}:
            raise ValueError("gauge_capability_requires_both_indices")
        bound = self.fields["Cg"]
        if bound.lower is None or bound != self.fields["Cgk"] or bound != BoundsCriterion(unit="无量纲", lower=bound.lower):
            raise ValueError("gauge_capability_requires_one_inclusive_minimum")

    @property
    def limit_quote(self) -> str:
        return f"两个指数均须 ≥ {self.fields['Cg'].lower}"

    @property
    def conflict_quote(self) -> str:
        return f"若该阈值与 {self.fields['Cg'].lower} 不同，登记冲突交客户裁决"

    def matches_rule(self, rule: str) -> bool:
        return self.conflict_quote in rule and re.search(re.escape(self.limit_quote) + r"(?!\d|\.\d)", rule) is not None


Inspection = SampleColumns | ReportResults | ReportSignatures | IndexedDrawing
MaterialListChecks = RequiredColumns | RequiredSignatures | DrawingIdentity | ProcessTrace
MeasurementSystem = PlanCoverage | StudyCoverage | PlanStudy | OutgoingStudy | GaugeCapability
ProcessCapability = ProcessLimits | PerformanceLimit | ResultsOrPlan | DirectoryCoverage | DrawingCoverage
RiskAnalysis = RiskScores | FeatureLists | PlanFeatures | OperationSources
ControlPlan = StageTrace | ProductionPlan | CapabilityControl | RevisionHistory | PlanCounterparts | OutgoingInspection | AuditTests | SpcDimensions | DrawingFeatures | SamplingPlan
FeatureListChecks = SignedHeader | FeatureRecords | FeatureMatching
ProcessFlow = FeatureLegend | InspectionSymbols | ControlledImprint

OriginalObligation = (
    Inspection
    | MaterialListChecks
    | MeasurementSystem
    | ProcessCapability
    | RiskAnalysis
    | ControlPlan
    | FeatureListChecks
    | ProcessFlow
    | RequiredSearch
    | Accreditation
    | MaterialSources
    | TrialApproval
)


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
class WrittenValue:
    """A value must differ from its label. References alone do not specify a quantity."""

    labels: tuple[str, ...]
    blank_tokens: tuple[str, ...]
    references: tuple[str, ...] = ()

    def accepts(self, raw: object) -> bool:
        text = compact(raw).rstrip(":：")
        return not is_blank_token(text, blank_tokens=(*self.blank_tokens, *self.labels)) and (not any(word in text for word in self.references) or any(char.isdecimal() for char in text))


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
class CellSearch:
    """One matching value in the selected cells suffices. Absence requires a closed search."""

    customer: str
    field: str
    requirement: str
    pattern: re.Pattern[str]

    unit: Literal["line", "cell"] = "line"

    def matches(self, text: str) -> bool:
        if self.unit == "cell":
            return self.pattern.search(text) is not None
        return any(self.pattern.search("".join(line.split())) for line in text.splitlines())

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return {}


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
class SingleOption:
    """Exactly one marked option, from the declared alternatives."""

    allowed: tuple[str, ...]


@dataclass(frozen=True)
class PictureColumn:
    sheets: Literal["all", "any"]


@dataclass(frozen=True)
class Signature:
    picture_alone: bool
    prompt_words: tuple[str, ...]

    def is_prompt(self, value: str) -> bool:
        return "签名" in value and any(word in value for word in self.prompt_words)


@dataclass(frozen=True)
class HistoryDate:
    endpoint: Literal["first", "last"]
    blank_tokens: tuple[str, ...] = ()


@dataclass(frozen=True)
class _FormSpec:
    """One or more occurrences per declared role. The reader cannot shrink the set of fields."""

    customer: str
    fields: Mapping[str, NonEmptyExpect | InSetExpect | DelimitedPair | SingleOption | WrittenValue | PictureColumn | Signature | HistoryDate]

    def __post_init__(self) -> None:
        if not self.fields:
            raise ValueError("empty_form_fields")
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return {key: value for key, value in self.fields.items() if isinstance(value, (NonEmptyExpect, InSetExpect))}


@dataclass(frozen=True)
class FormFields(_FormSpec):
    """Fields located by a form reader."""


@dataclass(frozen=True)
class ReportHeader(_FormSpec):
    """One form per matching worksheet, with all fields read by the kernel."""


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
class KeyedColumn:
    """One value per physical row with an applicable key, including merged continuations."""

    customer: str
    key: str
    field: str
    predicate: BoundsCriterion | InSetExpect
    end: Literal["first_blank", "sheet_end"]
    skip_keys: tuple[str, ...] = ()

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return {self.field: self.predicate}


@dataclass(frozen=True)
class EachCriterion:
    """Apply one frozen predicate to every occurrence selected from a table."""

    customer: str
    subjects: tuple[str, ...]
    predicate: BoundsCriterion | InSetExpect | NonEmptyExpect | DecimalPlaces | Marked | ContainsDigit | WrittenValue | DelimitedPair
    field: str | None = None

    def declarations(self) -> Mapping[str, FieldCriterion]:
        if isinstance(self.predicate, (DecimalPlaces, Marked, ContainsDigit, WrittenValue, DelimitedPair)):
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

    def __post_init__(self) -> None:
        if not self.fields or len(set(self.fields)) != len(self.fields) or not all(self.fields):
            raise ValueError("distinct_guard_fields_required")


@dataclass(frozen=True)
class TextPattern:
    pattern: re.Pattern[str]
    requirement: str

    def accepts(self, text: str) -> bool:
        return self.pattern.fullmatch("".join(text.split())) is not None


@dataclass(frozen=True)
class LineItems:
    """A grouped entry has one line per serial and, if specified, per name."""

    serial: str
    written: NonEmptyExpect
    count_names: bool = False

    @staticmethod
    def count(value: object) -> int:
        return sum(bool(line.strip()) for line in str(value).splitlines()) if value is not None else 0


@dataclass(frozen=True)
class ColumnReferences:
    """Each reference must resolve to a key in its own table."""

    customer: str
    key: str
    field: str
    token: re.Pattern[str]

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return {}


@dataclass(frozen=True)
class SampleRequired:
    """At least one numeric reading and a blank or zero nominal."""

    directions: InSetExpect


@dataclass(frozen=True)
class ExplicitMethod:
    rejected: frozenset[str]


@dataclass(frozen=True)
class QualitativeTools:
    allowed: tuple[str, ...]


@dataclass(frozen=True)
class InspectionRows:
    """One obligation per inspection record. The predicate fixes the section and empty-set semantics."""

    customer: str
    check: Literal["tolerance", "distinct"] | ExplicitMethod | QualitativeTools | InSetExpect

    @property
    def section(self) -> str | None:
        if isinstance(self.check, ExplicitMethod):
            return None
        return "非尺寸" if isinstance(self.check, InSetExpect) else "尺寸"

    @property
    def columns(self) -> tuple[str, ...]:
        if isinstance(self.check, ExplicitMethod):
            return ("供方检查方法/检查工具",)
        return ("检查数据", "判定结果", "判定标准") if self.check == "tolerance" else ("检查数据", "判定结果")

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return {"检查数据": self.check} if isinstance(self.check, InSetExpect) else {}


@dataclass(frozen=True)
class RowMeasurements:
    """The same selected series supplies every operand, including non-leading samples."""

    customer: str
    check: SampleRequired | MeasurementFormula
    directions: InSetExpect | None = None
    target_sheets: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        calculated = isinstance(self.check, MeasurementFormula) and self.check.kind != "tolerance_interval"
        if calculated != (self.directions is not None):
            raise ValueError("calculated_metric_requires_directions")

    @property
    def columns(self) -> tuple[str, ...]:
        if isinstance(self.check, SampleRequired):
            return ("测点号", "主要控制方向", "名义值", "测量偏差值", "Centering")
        common = ("测点号", "上公差", "下公差", "测量偏差值", "Centering")
        if self.check.kind == "tolerance_interval":
            return (*common, "名义值")
        return (*common, "主要控制方向", "名义值" if self.check.kind == "centering" else "Range")

    def declarations(self) -> Mapping[str, FieldCriterion]:
        if isinstance(self.check, SampleRequired):
            return {}
        field = {"tolerance_interval": "测量偏差值", "centering": "Centering", "normalized_range": "Range"}[self.check.kind]
        return {field: self.check}


@dataclass(frozen=True)
class MagnitudeLimit:
    maximum: Decimal
    warn_above: Decimal
    allowed_tokens: tuple[str, ...] = ()

    @property
    def bounds(self) -> BoundsCriterion:
        return BoundsCriterion(unit="无量纲", lower=-self.maximum, upper=self.maximum, allowed_tokens=self.allowed_tokens)


@dataclass(frozen=True)
class EachRow:
    """Check every selected row, optionally when any of its guard fields matches."""

    customer: str
    key: str
    fields: tuple[str, ...]
    predicate: InSetExpect | NonEmptyExpect | BoundsCriterion | MagnitudeLimit | DecimalPlaces | ExactlyOne | TextPattern | LineItems
    when: RowCondition | None = None

    def __post_init__(self) -> None:
        if not self.fields or len(set(self.columns)) != len(self.columns):
            raise ValueError("distinct_row_operands_required")

    @property
    def columns(self) -> tuple[str, ...]:
        guards = self.when.fields if self.when else ()
        serial = (self.predicate.serial,) if isinstance(self.predicate, LineItems) else ()
        return self.key, *serial, *(name for name in guards if name != self.key and name not in self.fields), *self.fields

    def declarations(self) -> Mapping[str, FieldCriterion]:
        declarations: dict[str, FieldCriterion] = {}
        if self.when and self.when.required:
            declarations.update(dict.fromkeys(self.when.fields, self.when.required))
        expected = self.predicate.written if isinstance(self.predicate, LineItems) else self.predicate
        if isinstance(expected, MagnitudeLimit):
            expected = expected.bounds
        if not isinstance(expected, (DecimalPlaces, ExactlyOne, TextPattern)):
            declarations.update(dict.fromkeys(self.fields, ConditionalCriterion(expected) if self.when else expected))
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

    written: NonEmptyExpect = NonEmptyExpect()

    def __post_init__(self) -> None:
        if not self.fields or len(set(self.columns)) != len(self.columns):
            raise ValueError("distinct_row_operands_required")

    @property
    def columns(self) -> tuple[str, ...]:
        return (self.when[0], *self.fields) if self.when else self.fields

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return {}


@dataclass(frozen=True)
class StepMarks:
    """Each operation needs a mark. Where required, adjacent rows must share a mark column or be linked."""

    customer: str
    key: str
    fields: tuple[str, ...]
    connected: bool = False
    written_only: bool = False

    @property
    def columns(self) -> tuple[str, ...]:
        return self.key, *self.fields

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
    written: NonEmptyExpect

    def __post_init__(self) -> None:
        if not self.fields or self.key in self.fields:
            raise ValueError("distinct_row_operands_required")
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))

    @property
    def columns(self) -> tuple[str, ...]:
        return self.key, *self.fields

    def bind(self, audit_at: datetime) -> RowFields:
        return RowFields(self.customer, self.key, {role: value.bind(audit_at) if isinstance(value, DeadlineCriterion) else value for role, value in self.fields.items()}, self.written)

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return {role: ConditionalCriterion(value) for role, value in self.fields.items()}


@dataclass(frozen=True)
class RowCalculation:
    customer: str
    key: str
    formula: Ratio | RoundedProduct
    percentages: tuple[str, ...] = ()
    pdf_rounding: bool = False
    grouped_numbers: bool = False
    unread_pdf_numbers: bool = False

    def __post_init__(self) -> None:
        if not self.formula.operands or len(set(self.columns)) != len(self.columns) or not set(self.percentages).issubset(self.columns[1:]):
            raise ValueError("distinct_row_operands_required")

    @property
    def columns(self) -> tuple[str, ...]:
        return self.key, self.formula.result, *self.formula.operands

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return {}


@dataclass(frozen=True)
class RowSummary:
    """A match in any detail row constrains a single conclusion and its follow-up."""

    customer: str
    key: str | None
    when: RowCondition
    conclusion: str
    allowed_phrases: tuple[str, ...]
    follow_up: str
    written: NonEmptyExpect
    always_follow_up: bool

    def __post_init__(self) -> None:
        if not self.allowed_phrases or self.conclusion == self.follow_up:
            raise ValueError("summary_requires_conclusion_and_follow_up")

    @property
    def columns(self) -> tuple[str, ...]:
        return (self.key, *self.when.fields) if self.key else self.when.fields

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return {self.conclusion: self.written, self.follow_up: self.written if self.always_follow_up else ConditionalCriterion(self.written)}


@dataclass(frozen=True)
class RowRating:
    """Derive a rating from the same record's description, with an explicit applicability rule."""

    customer: str
    formula: PfmeaScoreFormula
    required: NonEmptyExpect
    records: Literal["written_description", "either_field"]

    @property
    def columns(self) -> tuple[str, str]:
        return ("失效影响", "严重度") if self.formula.maximum else ("现行探测控制", "探测度")

    def declarations(self) -> Mapping[str, FieldCriterion]:
        presence = self.required if self.records == "written_description" else ConditionalCriterion(self.required)
        return {self.columns[1]: (presence, self.formula)}


@dataclass(frozen=True)
class RowDimensions:
    """Every applicable cell must name each dimension independently."""

    customer: str
    field: str
    names: tuple[tuple[str, ...], ...]
    prefix_headers: tuple[str, ...] = ()

    @property
    def columns(self) -> tuple[str]:
        return (self.field,)

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return {}


@dataclass(frozen=True)
class WrittenColumn:
    customer: str
    field: str
    written: NonEmptyExpect
    predicate: ContainsDigit | Marked

    @property
    def columns(self) -> tuple[str, ...]:
        return (self.field,)

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return {}


ReportCriterion = ReportHeader | TriggeredColumn | RowFields | FilledRow | RowChoice | WrittenColumn
KeyTableCriterion = EachRow | RowCalculation | RowSummary | ReportHeader
RowCriterion = RowDimensions | RowRating | EachRow | RowDateOrder | RowPresence


@dataclass(frozen=True)
class DetailRows:
    """Bind the row predicate to a source domain. Merged keys apply to every physical row."""

    row: EachRow | RowPresence
    blanks: tuple[str, ...]
    stops: tuple[str, ...]
    continuation: Literal["keyed", "after_first", "anchor_only"] = "keyed"
    reject_orphans: NonEmptyExpect | None = None
    notes: tuple[str, ...] = ()
    spanning_notes: tuple[str, ...] = ()
    nonempty: Literal["sheet", "workbook", "optional"] = "sheet"
    stop_in: Literal["lead", "row", "key_label"] = "lead"
    section_headers: bool = False
    fallback_key: str | None = None
    exempt_key: str | None = None

    def __post_init__(self) -> None:
        if self.exempt_key is not None and (not self.exempt_key.strip() or self.exempt_key.casefold() in self.blanks):
            raise ValueError("exemption_requires_written_key")

    @property
    def key(self) -> str:
        if isinstance(self.row, EachRow):
            return self.row.key
        if self.row.when is None:
            raise ValueError("detail_anchor_required")
        return self.row.when[0]

    @property
    def customer(self) -> str:
        return self.row.customer

    def declarations(self) -> Mapping[str, FieldCriterion]:
        return self.row.declarations()


class SheetDomain(Enum):
    """Object families in structured reports. No program can supply an enumerator."""

    INSPECTION = PpapDocumentType.DIMENSION_MEASUREMENT_REPORT, FormFields | InspectionRows
    MEASUREMENTS = PpapDocumentType.DIMENSION_MEASUREMENT_REPORT, FormFields | EachRow | RowMeasurements | ColumnReferences
    TESTS = PpapDocumentType.DPVR, EachCriterion
    TEST_RESULTS = PpapDocumentType.DPVR, EachRow, ("实际试验结果",)
    TEST_TYPES = PpapDocumentType.DPVR, EachRow, ("试验类型",)
    TEST_QUANTITY = PpapDocumentType.DPVR, EachCriterion, ("样品数量",)
    FIXTURES = PpapDocumentType.CHECKING_FIXTURE_APPROVAL_REPORT, CellSearch
    TOOLING = PpapDocumentType.TOOLING_APPROVAL_REPORT, FormFields | EachRow | EachCriterion
    RISKS = PpapDocumentType.PFMEA, FormFields | RowDimensions | RowRating | OperationCoverage
    PROCESS = PpapDocumentType.PROCESS_FLOW_CHART, FormFields | RowPresence | EachRow | StepMarks | CellSearch
    CONTROL = PpapDocumentType.CONTROL_PLAN, FormFields | DetailRows | OperationCoverage
    CHARACTERISTICS = PpapDocumentType.CONTROL_PLAN, RowPresence, ("特殊特性分类", "产品", "过程")
    METHODS = PpapDocumentType.CONTROL_PLAN, RowPresence, ("特殊特性分类", "控制方法")
    FREQUENCY = PpapDocumentType.CONTROL_PLAN, RowPresence, ("频率/频次",)
    FEATURES = PpapDocumentType.PROCESS_SPECIAL_CHARACTERISTIC_LIST, FormFields | EachRow | CellSearch

    @property
    def doc_type(self) -> PpapDocumentType:
        return self.value[0]

    def accepts(self, criterion: TableCriterion) -> bool:
        if not isinstance(criterion, self.value[1]):
            return False
        if isinstance(criterion, RowPresence):
            if self is SheetDomain.PROCESS:
                return criterion.customer == "蔚来" and criterion.fields in (("产品特殊特性",), ("过程特殊特性",))
            return criterion.customer == "蔚来" and criterion.columns == self.value[2] and bool(criterion.when) == (self is not SheetDomain.FREQUENCY)
        if isinstance(criterion, EachRow) and self in (SheetDomain.TEST_RESULTS, SheetDomain.TEST_TYPES):
            return criterion.customer == "蔚来" and criterion.key == "序号" and criterion.fields == self.value[2]
        if isinstance(criterion, FormFields):
            kinds = {type(predicate) for predicate in criterion.fields.values()}
            if self is SheetDomain.INSPECTION:
                return criterion.customer == "理想" and (kinds == {NonEmptyExpect} or (tuple(criterion.fields) == ("报告标题",) and kinds == {InSetExpect}))
            if self is SheetDomain.TOOLING:
                return len(kinds) == 1 and kinds <= {NonEmptyExpect, Signature, PictureColumn}
            if self is SheetDomain.RISKS:
                return kinds in ({NonEmptyExpect}, {HistoryDate})
            if self is SheetDomain.FEATURES:
                return criterion.customer == "理想"
        if isinstance(criterion, OperationCoverage):
            return criterion.target == ("PFMEA" if self is SheetDomain.RISKS else "控制计划")
        if isinstance(criterion, EachCriterion):
            if self is SheetDomain.TOOLING:
                return criterion.subjects == ("实物确认",)
            if self is SheetDomain.TEST_QUANTITY:
                return criterion.customer == "蔚来" and criterion.subjects == self.value[2]
            allowed = {"报告编号", "样品数量", "判定或结论", "试验类型"} if criterion.customer == "理想" else {"报告编号"}
            return len(criterion.subjects) == 1 and criterion.subjects[0] in allowed
        return True


TableCriterion = (
    RowCriterion
    | StepMarks
    | CellSearch
    | OperationCoverage
    | RowMeasurements
    | ColumnReferences
    | InspectionRows
    | ReportCriterion
    | KeyTableCriterion
    | KeyedColumn
    | EachCriterion
    | FilledGrid
    | DetailRows
    | RowDateOrder
    | FormFields
)


if TYPE_CHECKING:
    type ReportBinding = SheetDomain | ReportLayout | KeyTableLayout | ColumnLayout | SectionLayout | DetailTableLayout | GridLayout | LabelLayout | NumberedLayout | WarrantLayout


@dataclass(frozen=True)
class StructuralPrerequisite:
    """Statically declared structural prerequisite owned by an earlier clause in the same leaf."""

    sheet_clause_id: str | None = None
    sheet_point_id: str | None = None
    table_clause_id: str | None = None
    table_point_id: str | None = None
    table_columns: tuple[str, ...] = ()
    rows_clause_id: str | None = None
    rows_point_id: str | None = None


@dataclass(frozen=True)
class BoundReport:
    criterion: TableCriterion
    layout: ReportBinding
    prerequisite: StructuralPrerequisite | None = None

    def __post_init__(self) -> None:
        from audit.tools.carrier_proofs import ColumnLayout, DetailTableLayout, GridLayout, KeyTableLayout, LabelLayout, NumberedLayout, ReportLayout, SectionLayout, WarrantLayout

        if isinstance(self.layout, (KeyTableLayout, DetailTableLayout, NumberedLayout)):
            columns = dict(self.layout.columns)
            if len(columns) != len(self.layout.columns) or any(not name or not spec for name, spec in columns.items()):
                raise TypeError("incompatible_report_layout")
        match self.layout:
            case SheetDomain():
                valid = self.layout.accepts(self.criterion)
            case ReportLayout():
                valid = isinstance(self.criterion, ReportCriterion)
            case KeyTableLayout():
                if isinstance(self.criterion, ReportHeader):
                    valid = set(self.criterion.fields) <= dict(self.layout.header).keys()
                else:
                    each = self.criterion
                    valid = (
                        isinstance(each, (EachRow, RowSummary, RowCalculation))
                        and (each.key is None or each.key == self.layout.key)
                        and {self.layout.key, *each.columns} <= dict(self.layout.columns).keys()
                        and (not isinstance(each, RowSummary) or {each.conclusion, each.follow_up} <= dict(self.layout.header).keys())
                    )
            case ColumnLayout():
                valid = isinstance(self.criterion, KeyedColumn) and {self.criterion.key, self.criterion.field} <= set(self.layout.columns)
            case WarrantLayout():
                from audit.checker_lib.psw import required_warrant, supplier_format

                valid = (
                    self.criterion in (required_warrant(self.criterion.customer), supplier_format(self.criterion.customer))
                    or isinstance(self.criterion, EachCriterion)
                    and self.criterion.subjects == ("重量",)
                )
            case NumberedLayout():
                if isinstance(self.criterion, FormFields):
                    valid = set(self.criterion.fields) == dict(self.layout.header).keys()
                else:
                    valid = isinstance(self.criterion, (EachRow, RowDateOrder)) and self.criterion.key == self.layout.key and set(self.criterion.columns) <= dict(self.layout.columns).keys()
            case DetailTableLayout():
                roles = dict(self.layout.columns).keys()
                valid = (
                    isinstance(self.criterion, DetailRows)
                    and set(self.criterion.row.columns) <= roles
                    and len(dict(self.layout.adjacent)) == len(self.layout.adjacent)
                    and all(role != left and {role, left} <= roles for role, left in self.layout.adjacent)
                )
            case GridLayout():
                valid = isinstance(self.criterion, FilledGrid) and bool(self.layout.titles)
            case LabelLayout():
                valid = isinstance(self.criterion, EachCriterion) and set(self.criterion.subjects) == dict(self.layout.aliases).keys() and bool(self.criterion.subjects)
            case SectionLayout():
                valid = isinstance(self.criterion, EachCriterion) and bool(self.criterion.subjects) and self.criterion.field is not None
            case _:
                valid = False
        if not valid:
            raise TypeError("incompatible_report_layout")

    def at(self, audit_at: datetime) -> BoundReport:
        return BoundReport(self.criterion.bind(audit_at), self.layout, self.prerequisite) if isinstance(self.criterion, RowFields) else self


@dataclass(frozen=True)
class BoundForm:
    criterion: SignedForm
    layout: FormLayout


Submission = SubmissionIdentity | SubmissionParties | Endorsement | SubmissionLevel | SubmissionReasons | WarrantResults | PartIdentity
Standalone = ObservedSearch | OriginalObligation | Submission | FileFormat | OrderSignatures | Warrant | PackagingContent | TraceableAreas | FormColumns | DeliveryRecord | ApprovalRoute


@dataclass(frozen=True)
class UnsupportedCarrier:
    """Only binding to an actual input can produce this plan."""

    formats: frozenset[str]


DeclaredObligation = BoundReport | BoundForm | Standalone
BoundObligation = DeclaredObligation | UnsupportedCarrier
ClauseCriteria = Mapping[str, FieldCriterion] | BoundObligation


def part_identity_criterion(left_role: str, right_role: str) -> RelationCriterion:
    return RelationCriterion(left_role=left_role, right_role=right_role, target_side="left", comparison=ValueComparison.TEXT, merge_scope="file")


OPERATION_PAIR_CRITERION = RelationCriterion(
    left_role="过程流程图",
    right_role="潜在过程失效模式及后果分析",
    target_side="right",
    comparison=ValueComparison.NORMALIZED_CONTAINMENT,
)


def declared_fields(plan: BoundObligation) -> Mapping[str, FieldCriterion] | None:
    if isinstance(plan, BoundReport):
        return plan.criterion.declarations()
    if isinstance(plan, OperationSources):
        return {OPERATION_PAIR_CRITERION.left_role: (OPERATION_PAIR_CRITERION,)}
    if isinstance(plan, PfmeaCoverage):
        return {"控制计划": (part_identity_criterion("控制计划", "潜在过程失效模式及后果分析"),)}
    if isinstance(plan, ListCoverage):
        left_role = "过程流程图" if plan.target == "流程图" else plan.target
        identity = part_identity_criterion(left_role, "过程特殊特性清单")
        return {left_role: (identity, plan.comparison) if plan.comparison is not None else (identity,)}
    if isinstance(plan, DeliveryRecord):
        return plan.declarations()
    if isinstance(plan, (ReportLimits, StudyCoverage)):
        return plan.fields
    if isinstance(plan, IndexedDrawing) and plan.comparison is not None:
        return {plan.comparison.left_role: plan.comparison}
    if isinstance(plan, (DrawingCoverage, DrawingIdentity)):
        return {plan.comparison.left_role: (plan.comparison,)}
    if isinstance(plan, FeatureMatching):
        return {item.left_role: (item,) for item in plan.comparisons}
    if isinstance(plan, RiskScores):
        return {f"初始{letter}": plan.bounds for letter in plan.roles.values()}
    if isinstance(plan, PlanCounterparts):
        return {plan.identity[0].left_role: plan.identity}
    if isinstance(plan, (OutgoingInspection, AuditTests)):
        return {plan.identity.left_role: plan.identity}
    return None
