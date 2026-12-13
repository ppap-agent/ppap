"""Source-bound operands for composing audit checks. These types do not make business decisions."""

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Generic, Literal, TypeAlias, TypeVar

from documents.original import scalar

from audit.clause_execution import record_checkpoint
from audit.contracts import AuditEvidence, EvidenceSource
from audit.engine.rule_engine.fluent import Row, Sheet
from audit.proofs import (
    BoundsCriterion,
    ClauseProof,
    EqualsExpect,
    InBoundsExpect,
    InSetExpect,
    Met,
    NonEmptyExpect,
    NotApplicable,
    ScalarExpect,
    ScopeDefect,
    TargetCheckpoint,
    TargetDefect,
    Undetermined,
    Violated,
    bound_value,
    proof_all,
)
from audit.proofs import (
    ReadScope as ReadScope,
)
from audit.proofs import (
    UnreadGap as UnreadGap,
)
from audit.proofs import (
    is_blank_token as is_blank_token,
)
from audit.tools.compare import FieldLabel
from audit.tools.measurement_formula import ScoreOperands


@dataclass(frozen=True, slots=True)
class FieldFact:
    """One bound field: never substitute the header's location or a nearby cell for its value."""

    role: str
    state: Literal["known", "blank", "missing", "unresolved"]
    value: object
    header: EvidenceSource | None
    source: EvidenceSource | None
    # Only an explicitly unit-bearing role may inherit its own header's suffix.
    unit: str | None


def read_field(row: Row, role: str, *, cite: Callable[[Any, int, int], EvidenceSource], uncomputed: Callable[[Sheet, int, int], bool]) -> FieldFact:
    """Bind facts from a Fluent row; the source reader supplies original-address and formula observations."""
    column = row.columns.get(role)
    if column is None:
        return FieldFact(role, "missing", None, None, None, None)
    observed = row.observation(role)
    header_row, unit = column.heading_for(row.row_index, row.section.header_row)
    header = cite(row.ws, header_row, column.header_col)
    source = cite(row.ws, row.row_index, column.header_col)
    state = observed.state
    if state == "blank" and uncomputed(Sheet(row.ctx, row.ws), row.row_index, column.header_col):
        state = "unresolved"
    return FieldFact(role, state, observed.value, header, source, unit)


@dataclass(frozen=True, slots=True)
class SourceCoverage:
    """Coverage of a selected source's table read, not evidence that its missing entries are absent."""

    version: str
    name: str
    limitation: str
    conversion: AuditEvidence | None


_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class Read(Generic[_T]):
    raw: _T
    source: EvidenceSource
    label_source: EvidenceSource | None = None
    inline_label: FieldLabel | None = None


@dataclass(frozen=True, slots=True)
class MissingSlot:
    searched: ReadScope


@dataclass(frozen=True, slots=True)
class Unread:
    reason: str
    source: EvidenceSource | None = None


RawFact: TypeAlias = Read[_T] | MissingSlot | Unread


def _non_read(
    fact: MissingSlot | Unread,
    *,
    point_id: str,
    field: str,
    rule_quote: str,
    merge_scope: Literal["clause", "file", "batch"] = "clause",
) -> ClauseProof:
    if isinstance(fact, Unread):
        gap = UnreadGap(point_id=point_id, scope_label=field, reason=fact.reason, sources=(fact.source,) if fact.source else (), merge_scope=merge_scope)
        return ClauseProof(outcomes=(Undetermined(gap=gap),))

    scope = fact.searched
    if scope.is_complete and scope.searched_sources:
        defect = ScopeDefect(
            point_id=point_id,
            requirement=f"提供{field}",
            observation="已核查所需范围，未找到该字段",
            rule_quote=rule_quote,
            scope=scope,
            sources=scope.searched_sources,
            merge_scope=merge_scope,
        )
        return ClauseProof(outcomes=(Violated(defect=defect),), scope=scope)

    gaps = scope.unread or (UnreadGap(point_id=point_id, scope_label=field, reason="缺少完整查找依据", sources=scope.searched_sources, merge_scope=merge_scope),)
    return ClauseProof(outcomes=tuple(Undetermined(gap=gap) for gap in gaps), scope=scope)


def _text_value(fact: Read[Any]) -> str:
    return "" if fact.raw is None else str(scalar(fact.raw))


@dataclass(frozen=True)
class RowFilter:
    """Only a known discriminator can exclude a row. Unrelated cells do not determine membership."""

    roles: tuple[str, ...]
    accepts: Callable[[Read[Any]], bool]

    def includes(self, fields: Mapping[str, RawFact[Any]]) -> bool:
        return any(not isinstance(value := fields[role], Read) or self.accepts(value) for role in self.roles)


def rows_with_value(roles: tuple[str, ...], required: NonEmptyExpect) -> RowFilter:
    return RowFilter(roles, lambda value: not required.is_violated_by(_text_value(value)))


def _bound_check(
    fact: Read[Any] | Unread,
    expect: ScalarExpect | BoundsCriterion,
    point_id: str,
    field: str,
    rule_quote: str,
    merge_scope: Literal["clause", "file", "batch"] = "clause",
) -> tuple[TargetCheckpoint, ...]:
    if fact.source is None:
        return ()
    check = TargetCheckpoint(
        point_id=point_id,
        field=field,
        file_version_id=fact.source.file_version_id,
        locator=fact.source.locator,
        source_kind=fact.source.kind,
        inline_label=fact.inline_label if isinstance(fact, Read) else None,
        rule_quote=rule_quote,
        expect=expect,
        merge_scope=merge_scope,
        unit_sources=(fact.label_source,) if isinstance(expect, BoundsCriterion) and isinstance(fact, Read) and fact.label_source else (),
    )
    record_checkpoint(check)
    return (check,)


def check_non_empty(
    fact: RawFact[Any],
    *,
    point_id: str,
    field: str,
    rule_quote: str,
    blank_tokens: Collection[str] = (),
    merge_scope: Literal["clause", "file", "batch"] = "clause",
) -> ClauseProof:
    return check_scalar(fact, NonEmptyExpect(blank_tokens=tuple(blank_tokens)), point_id=point_id, field=field, rule_quote=rule_quote, merge_scope=merge_scope)


def check_in_set(
    fact: RawFact[Any],
    *,
    point_id: str,
    field: str,
    allowed: Sequence[str],
    rule_quote: str,
    blank_tokens: Collection[str] = (),
    exempt_tokens: Collection[str] = (),
    case_insensitive: bool = False,
    compact_match: bool = True,
) -> ClauseProof:
    expect = InSetExpect(allowed=tuple(allowed), blank_tokens=tuple(blank_tokens), exempt_tokens=tuple(exempt_tokens), case_insensitive=case_insensitive, compact_match=compact_match)
    return check_scalar(fact, expect, point_id=point_id, field=field, rule_quote=rule_quote)


def check_scalar(
    fact: RawFact[Any],
    expect: ScalarExpect | BoundsCriterion,
    *,
    point_id: str,
    field: str,
    rule_quote: str,
    merge_scope: Literal["clause", "file", "batch"] = "clause",
) -> ClauseProof:
    """Bind an original once. Only a rule predicate can turn it into a verdict."""
    if isinstance(fact, MissingSlot):
        return _non_read(fact, point_id=point_id, field=field, rule_quote=rule_quote, merge_scope=merge_scope)
    checks = _bound_check(fact, expect, point_id, field, rule_quote, merge_scope)
    if isinstance(fact, Unread):
        proof = _non_read(fact, point_id=point_id, field=field, rule_quote=rule_quote, merge_scope=merge_scope)
        return proof.model_copy(update={"target_checks": checks})
    actual = _text_value(fact)
    if isinstance(expect, InSetExpect) and expect.exempts(actual):
        outcome = NotApplicable(basis=f"{field}的原件值「{actual}」属于本条豁免范围", witnesses=(fact.source,))
        return ClauseProof(outcomes=(outcome,), target_checks=checks)
    satisfied = expect.evaluate(actual) if isinstance(expect, BoundsCriterion) else not expect.is_violated_by(actual)
    if satisfied is None:
        gap = UnreadGap(point_id=point_id, scope_label=field, reason="无法从原件读取可比较的数值", sources=(fact.source,), merge_scope=merge_scope)
        return ClauseProof(outcomes=(Undetermined(gap=gap),), target_checks=checks)
    if satisfied:
        witnesses = (fact.source, fact.label_source) if fact.label_source else (fact.source,)
        authority = (expect.authority_source,) if isinstance(expect, EqualsExpect) else ()
        return ClauseProof(target_checks=checks, outcomes=(Met(witnesses=(*witnesses, *authority), summary=f"{field}符合条款要求"),))
    violation = InBoundsExpect(value=bound_value(actual, expect.unit), **expect.model_dump()) if isinstance(expect, BoundsCriterion) else expect
    defect = TargetDefect(
        point_id=point_id,
        field=field,
        source=fact.source,
        actual=actual,
        inline_label=fact.inline_label,
        expect=violation,
        rule_quote=rule_quote,
        merge_scope=merge_scope,
        unit_sources=checks[0].unit_sources,
    )
    return ClauseProof(target_checks=checks, outcomes=(Violated(defect=defect),))


def check_each(selected: Sequence[tuple[str, RawFact[Any]]], expect: ScalarExpect | BoundsCriterion, *, field: str, rule_quote: str) -> ClauseProof:
    """One original per selected point, in source order. An empty selection cannot establish PASS."""
    required = [(key, fact.source.location_key) for key, fact in selected if not isinstance(fact, MissingSlot) and fact.source is not None]
    proof = proof_all(*(check_scalar(fact, expect, point_id=key, field=field, rule_quote=rule_quote) for key, fact in selected))
    if required != [(point.point_id, point.location_key) for point in proof.target_checks]:
        raise ValueError("selected_field_mismatch")
    return proof


def check_in_bounds(
    fact: RawFact[Any],
    *,
    point_id: str,
    field: str,
    unit: str,
    rule_quote: str,
    lower: Decimal | None = None,
    upper: Decimal | None = None,
    lower_inclusive: bool = True,
    upper_inclusive: bool = True,
    allowed_tokens: Sequence[str] = (),
    require_number: bool = False,
) -> ClauseProof:
    criterion = BoundsCriterion(
        unit=unit.strip(),
        lower=lower,
        upper=upper,
        lower_inclusive=lower_inclusive,
        upper_inclusive=upper_inclusive,
        allowed_tokens=tuple(allowed_tokens),
        require_number=require_number,
    )
    return check_scalar(fact, criterion, point_id=point_id, field=field, rule_quote=rule_quote)


def check_pfmea_score(fact: Read[Any], operands: ScoreOperands, *, point_id: str, field: str, rule_quote: str) -> ClauseProof:
    if not operands.belongs_to(fact.source.file_version_id, fact.source.locator):
        gap = UnreadGap(point_id=point_id, scope_label=field, reason="无法定位同一行的评分说明及对应分值", sources=(operands.description, fact.source))
        return ClauseProof(outcomes=(Undetermined(gap=gap),))
    expected = Decimal(operands.formula.expected(operands.scores))
    criterion = BoundsCriterion(unit="原值", lower=expected, upper=expected, require_number=True, operands=operands)
    return check_scalar(fact, criterion, point_id=point_id, field=field, rule_quote=rule_quote)


def check_equals(
    fact: RawFact[Any],
    *,
    point_id: str,
    field: str,
    authority_value: str,
    authority_source: EvidenceSource,
    authority_role: str,
    rule_quote: str,
    case_insensitive: bool = False,
    compact_match: bool = True,
) -> ClauseProof:
    expect = EqualsExpect(authority_value=authority_value, authority_source=authority_source, authority_role=authority_role, case_insensitive=case_insensitive, compact_match=compact_match)
    return check_scalar(fact, expect, point_id=point_id, field=field, rule_quote=rule_quote)
