"""Source-bound operands for composing audit checks. These types do not make business decisions."""

from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Generic, Literal, TypeAlias, TypeVar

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
    ScopeDefect,
    TargetCheckpoint,
    TargetDefect,
    TargetExpect,
    Undetermined,
    Violated,
    bound_value,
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
    return "" if fact.raw is None else str(fact.raw)


def _bound_check(
    fact: Read[Any] | Unread,
    expect: NonEmptyExpect | InSetExpect | BoundsCriterion | EqualsExpect,
    point_id: str,
    field: str,
    rule_quote: str,
    merge_scope: Literal["clause", "file", "batch"] = "clause",
) -> tuple[TargetCheckpoint, ...]:
    if fact.source is None:
        return ()
    checks = (
        TargetCheckpoint(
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
        ),
    )
    if (bound := _BOUND_CHECKS.get()) is not None:
        bound.update(checks)
    return checks


def _check_read(
    fact: Read[Any],
    expect: TargetExpect,
    *,
    point_id: str,
    field: str,
    rule_quote: str,
    merge_scope: Literal["clause", "file", "batch"] = "clause",
) -> ClauseProof:
    actual = _text_value(fact)
    witnesses = (fact.source, fact.label_source) if fact.label_source else (fact.source,)
    criterion = BoundsCriterion.model_validate(expect.model_dump(exclude={"value"})) if isinstance(expect, InBoundsExpect) else expect
    checks = _bound_check(fact, criterion, point_id, field, rule_quote, merge_scope)
    if not expect.is_violated_by(actual):
        authority = (expect.authority_source,) if isinstance(expect, EqualsExpect) else ()
        return ClauseProof(target_checks=checks, outcomes=(Met(witnesses=(*witnesses, *authority), summary=f"{field}符合条款要求"),))
    unit_sources = (fact.label_source,) if isinstance(expect, InBoundsExpect) and fact.label_source else ()
    return ClauseProof(
        target_checks=checks,
        outcomes=(
            Violated(
                defect=TargetDefect(
                    point_id=point_id,
                    field=field,
                    source=fact.source,
                    actual=actual,
                    inline_label=fact.inline_label,
                    expect=expect,
                    rule_quote=rule_quote,
                    merge_scope=merge_scope,
                    unit_sources=unit_sources,
                )
            ),
        ),
    )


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
    expect: NonEmptyExpect | InSetExpect | EqualsExpect,
    *,
    point_id: str,
    field: str,
    rule_quote: str,
    merge_scope: Literal["clause", "file", "batch"] = "clause",
) -> ClauseProof:
    if not isinstance(fact, Read):
        proof = _non_read(fact, point_id=point_id, field=field, rule_quote=rule_quote, merge_scope=merge_scope)
        if isinstance(fact, Unread):
            return proof.model_copy(update={"target_checks": _bound_check(fact, expect, point_id, field, rule_quote, merge_scope)})
        return proof
    actual = _text_value(fact)
    if isinstance(expect, InSetExpect) and expect.exempts(actual):
        outcome = NotApplicable(basis=f"{field}的原件值「{actual}」属于本条豁免范围", witnesses=(fact.source,))
        return ClauseProof(outcomes=(outcome,), target_checks=_bound_check(fact, expect, point_id, field, rule_quote, merge_scope))
    return _check_read(fact, expect, point_id=point_id, field=field, rule_quote=rule_quote, merge_scope=merge_scope)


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
    return check_bounds(fact, criterion, point_id=point_id, field=field, rule_quote=rule_quote)


_BOUND_CHECKS: ContextVar[set[TargetCheckpoint] | None] = ContextVar("bound_checks", default=None)


@contextmanager
def capture_target_checks(enabled: bool) -> Iterator[set[TargetCheckpoint] | None]:
    """Read back the locations bound by the frozen clause before its proof is assembled."""
    bound: set[TargetCheckpoint] | None = set() if enabled else None
    token = _BOUND_CHECKS.set(bound)
    try:
        yield bound
    finally:
        _BOUND_CHECKS.reset(token)


def check_bounds(fact: RawFact[Any], criterion: BoundsCriterion, *, point_id: str, field: str, rule_quote: str) -> ClauseProof:
    if isinstance(fact, MissingSlot):
        return _non_read(fact, point_id=point_id, field=field, rule_quote=rule_quote)
    checks = _bound_check(fact, criterion, point_id, field, rule_quote)
    if isinstance(fact, Read):
        actual = _text_value(fact)
        decision = criterion.evaluate(actual)
        if decision is True:
            witnesses = (fact.source, fact.label_source) if fact.label_source else (fact.source,)
            outcome = Met(witnesses=witnesses, summary=f"{field}符合条款要求")
            return ClauseProof(target_checks=checks, outcomes=(outcome,))
        if decision is False:
            expect = InBoundsExpect(value=bound_value(actual, criterion.unit), **criterion.model_dump())
            return _check_read(fact, expect, point_id=point_id, field=field, rule_quote=rule_quote)
        fact = Unread(reason="无法从原件读取可比较的数值", source=fact.source)
    proof = _non_read(fact, point_id=point_id, field=field, rule_quote=rule_quote)
    return proof.model_copy(update={"target_checks": checks})


def check_pfmea_score(fact: Read[Any], operands: ScoreOperands, *, point_id: str, field: str, rule_quote: str) -> ClauseProof:
    if not operands.belongs_to(fact.source.file_version_id, fact.source.locator):
        gap = UnreadGap(point_id=point_id, scope_label=field, reason="无法定位同一行的评分说明及对应分值", sources=(operands.description, fact.source))
        return ClauseProof(outcomes=(Undetermined(gap=gap),))
    expected = Decimal(operands.formula.expected(operands.scores))
    criterion = BoundsCriterion(unit="原值", lower=expected, upper=expected, require_number=True, operands=operands)
    return check_bounds(fact, criterion, point_id=point_id, field=field, rule_quote=rule_quote)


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
