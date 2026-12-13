"""Check same-table references and variable-width measurement series."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from audit.models import EvidenceSource
from audit.proofs import (
    BoundsCriterion,
    ClauseProof,
    ColumnReferences,
    NonEmptyExpect,
    PointOutcome,
    RowMeasurements,
    SampleRequired,
    TargetCheckpoint,
    Undetermined,
    UnreadGap,
    bound_value,
    is_blank_token,
)
from audit.tools.audit_ir import RawFact, Read, Unread, check_scalar
from audit.tools.carrier_proofs import CarrierWorkbook, issue_proof, met_outcome, undetermined_unread, violated_scope
from audit.tools.layout_extractors import DetailRow
from audit.tools.measurement_formula import MeasurementFormula, MeasurementOperands


@dataclass(frozen=True)
class ReferenceTable:
    rows: tuple[DetailRow, ...]
    header: EvidenceSource
    searched: tuple[EvidenceSource, ...]
    incomplete: bool


@dataclass(frozen=True)
class SelectedReferences:
    tables: tuple[ReferenceTable, ...]
    layout: tuple[PointOutcome, ...]


def _token(raw: object) -> str:
    return "".join(str(raw).split()).upper()


def prove_references(carrier: CarrierWorkbook, rule: str, each: ColumnReferences, select: Callable[[CarrierWorkbook, str, ColumnReferences], SelectedReferences]) -> ClauseProof:
    if carrier.issue:
        return issue_proof(carrier, rule_text=rule, requirement=f"核对{each.field}与{each.key}")
    selected = select(carrier, rule, each)
    outcomes = list(selected.layout)
    for index, table in enumerate(selected.tables, 1):
        keys = {}
        incomplete = table.incomplete
        for row in table.rows:
            key = row.fields[each.key]
            if isinstance(key, Read):
                if not is_blank_token(key.raw):
                    keys[_token(key.raw)] = key.source
            else:
                incomplete = True
                outcomes.append(undetermined_unread(carrier, point_id=f"{index}/{row.row_index}/{each.key}", scope_label=each.key, reason="未读清被引用的编号", sources=_sources((key,))))
        if keys:
            outcomes.append(met_outcome(carrier, table.header, *keys.values()))
        for row in table.rows:
            ref = row.fields[each.field]
            point = f"{index}/{row.row_index}/{each.field}"
            if not isinstance(ref, Read):
                outcomes.append(undetermined_unread(carrier, point_id=point, scope_label=each.field, reason="未读清引用内容", sources=_sources((ref,))))
                continue
            for token in dict.fromkeys(each.token.findall(str(ref.raw).upper())):
                if token in keys:
                    outcomes.append(met_outcome(carrier, ref.source, keys[token], point_id=f"{point}/{token}"))
                elif incomplete:
                    outcomes.append(undetermined_unread(carrier, point_id=f"{point}/{token}", scope_label=each.field, reason=f"{each.key}列尚未读全，无法确认标记“{token}”", sources=(ref.source,)))
                else:
                    outcomes.append(
                        violated_scope(
                            carrier,
                            point_id=f"{point}/{token}",
                            requirement=f"{each.field}标记应有同页{each.key}",
                            observation=f"标记“{token}”未在同页{each.key}列找到",
                            rule_text=rule,
                            sources=(ref.source, *table.searched),
                        )
                    )
    return ClauseProof(outcomes=tuple(outcomes))


@dataclass(frozen=True)
class SampleRow:
    point: str
    key: Read[Any]
    row: DetailRow
    samples: tuple[Read[Any] | Unread, ...]


@dataclass(frozen=True)
class SelectedSeries:
    rows: tuple[SampleRow, ...]
    layout: tuple[PointOutcome, ...]
    searched: tuple[EvidenceSource, ...] = ()


def _sources(facts: Iterable[RawFact[Any]]) -> tuple[EvidenceSource, ...]:
    return tuple(f.source for f in facts if isinstance(f, (Read, Unread)) and f.source)


def _number(fact: RawFact[Any]) -> Decimal | None:
    return bound_value(str(fact.raw), "原值") if isinstance(fact, Read) else None


def _formula(
    rule: str, point: str, field: str, actual: RawFact[Any], formula: MeasurementFormula, upper: Read[Any], lower: Read[Any], nominal: Read[Any] | None, samples: tuple[Read[Any], ...]
) -> ClauseProof:
    operands = MeasurementOperands(formula=formula, upper=upper.source, lower=lower.source, nominal=nominal.source if nominal else None, measurements=tuple(f.source for f in samples))
    bounds = operands.bounds()
    if bounds is None or not isinstance(actual, Read) or actual.source.kind != "structure" or not operands.belongs_to(actual.source.file_version_id, actual.source.locator):
        return ClauseProof(
            outcomes=(Undetermined(gap=UnreadGap(point_id=point, scope_label=field, reason="缺少可逐格重算的同一测点原件数值和位置", sources=(*_sources((actual,)), *operands.sources()))),)
        )
    if not is_blank_token(actual.raw) and _number(actual) is None:
        return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id=point, scope_label=field, reason=f"{field}无法读成数值", sources=(actual.source,))),))
    criterion = BoundsCriterion(unit="原值", lower=bounds[0], upper=bounds[1], operands=operands, require_number=True)
    return check_scalar(actual, criterion, point_id=point, field=field, rule_quote=rule)


def prove_series(carrier: CarrierWorkbook, rule: str, each: RowMeasurements, select: Callable[[CarrierWorkbook, str, RowMeasurements], SelectedSeries]) -> ClauseProof:
    if carrier.issue:
        return issue_proof(carrier, rule_text=rule, requirement="核对测点实测列")
    selection = select(carrier, rule, each)
    outcomes = list(selection.layout)
    checkpoints: list[TargetCheckpoint] = []

    def append(proof: ClauseProof) -> None:
        outcomes.extend(proof.outcomes)
        checkpoints.extend(proof.target_checks)

    check = each.check
    directions = check.directions if isinstance(check, SampleRequired) else each.directions
    for entry in selection.rows:
        point = entry.point
        fields = entry.row.fields
        key = entry.key.source
        if directions:
            direction = fields["主要控制方向"]
            if not isinstance(direction, Read):
                outcomes.append(undetermined_unread(carrier, point_id=f"{point}/主要控制方向", scope_label="主要控制方向", reason="未读清测点的适用方向", sources=(key, *_sources((direction,)))))
                continue
            outcomes.append(met_outcome(carrier, key, direction.source))
            if directions.is_violated_by(str(direction.raw)):
                continue
        else:
            outcomes.append(met_outcome(carrier, key))
        values = tuple(f for f in entry.samples if isinstance(f, Read) and _number(f) is not None)
        unknown = tuple(f for f in entry.samples if isinstance(f, Unread))
        if isinstance(check, SampleRequired):
            nominal = fields["名义值"]
            if not isinstance(nominal, Read):
                outcomes.append(undetermined_unread(carrier, point_id=f"{point}/名义值", scope_label="名义值", reason="名义值尚未读清", sources=(key, *_sources((nominal,)))))
            elif is_blank_token(nominal.raw) or _number(nominal) == 0:
                outcomes.append(met_outcome(carrier, nominal.source))
            else:
                outcomes.append(
                    violated_scope(
                        carrier, point_id=f"{point}/名义值", requirement="该控制方向的名义值应为空或0", observation=f"名义值为“{nominal.source.excerpt}”", rule_text=rule, sources=(key, nominal.source)
                    )
                )
            if values:
                outcomes.append(met_outcome(carrier, values[0].source))
                continue
        interval = isinstance(check, MeasurementFormula) and check.kind == "tolerance_interval"
        if interval or isinstance(check, SampleRequired):
            if not values and not unknown:
                outcomes.append(
                    violated_scope(
                        carrier,
                        point_id=f"{point}/测量偏差值",
                        requirement="至少一个零件的实测列应有数值",
                        observation="该测点没有读到实测数值",
                        rule_text=rule,
                        sources=(key, *_sources(entry.samples)),
                    )
                )
        if isinstance(check, SampleRequired):
            if unknown:
                outcomes.append(undetermined_unread(carrier, point_id=f"{point}/测量偏差值", scope_label="测量偏差值", reason="实测值尚未读清", sources=_sources(unknown)))
            continue
        upper, lower = fields["上公差"], fields["下公差"]
        basis = (upper, lower)
        if interval:
            for role, fact in zip(("上公差", "下公差"), basis, strict=True):
                if isinstance(fact, Read) and is_blank_token(fact.raw):
                    append(check_scalar(fact, NonEmptyExpect(), point_id=f"{point}/{role}", field=role, rule_quote=rule))
        if not interval and not values and not unknown:
            outcomes.append(met_outcome(carrier, key, *_sources(entry.samples)))
            continue
        if not isinstance(upper, Read) or not isinstance(lower, Read):
            outcomes.append(undetermined_unread(carrier, point_id=f"{point}/公差", scope_label="上下公差", reason="公差尚未读清，无法确认计算条件", sources=(key, *_sources(basis))))
            continue
        if not interval and (_number(upper) is None or _number(lower) is None or _number(upper) == _number(lower)):
            outcomes.append(met_outcome(carrier, key, upper.source, lower.source))
            continue
        if unknown:
            outcomes.append(undetermined_unread(carrier, point_id=f"{point}/测量偏差值", scope_label="测量偏差值", reason="实测列尚未读全", sources=_sources(unknown)))
            if not interval:
                continue
        if interval and any(str(f.raw).strip().upper() in {"NA", "N/A"} for f in (upper, lower)):
            outcomes.append(met_outcome(carrier, upper.source, lower.source, *_sources(values)))
            continue
        if interval and any(is_blank_token(f.raw) for f in (upper, lower)):
            continue
        center = None if check.kind == "normalized_range" else fields["名义值"]
        if center is not None and not isinstance(center, Read):
            outcomes.append(undetermined_unread(carrier, point_id=f"{point}/名义值", scope_label="名义值", reason="未读清计算所需的名义值", sources=(key, *_sources((center,)))))
            continue
        if interval:
            for index, sample in enumerate(values, 1):
                append(_formula(rule, f"{point}/测量偏差值/{index}", "测量偏差值", sample, check, upper, lower, center, ()))
        else:
            metric = "Centering" if check.kind == "centering" else "Range"
            append(_formula(rule, f"{point}/{metric}", metric, fields[metric], check, upper, lower, center, values))
    return ClauseProof(outcomes=tuple(outcomes), target_checks=tuple(checkpoints))
