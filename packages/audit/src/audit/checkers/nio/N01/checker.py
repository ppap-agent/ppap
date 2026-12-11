"""全功能检验报告。"""

import re
from collections.abc import Callable, Iterator, Sequence
from decimal import Decimal

from audit.checker_lib.excel import read_cell
from audit.checker_lib.nio.proof_shard_a import (
    COVER_FIELDS,
    COVER_SHEETS,
    MEASUREMENT_ALIASES,
    MEASUREMENT_BLANKS,
    MEASUREMENT_EXCLUDE,
    MEASUREMENT_SHEETS,
    MEASUREMENT_TARGETS,
    ClauseEvidence,
    ScannedTable,
    check_workbook,
    decimal_number,
    fact_sources,
    label_cells,
    measurement_number,
    read_table,
    region,
    same_row_header,
    text,
)
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.kinds import PpapDocumentType
from audit.models import EvidenceSource
from audit.proofs import BoundsCriterion, ClauseProof, ConditionalCriterion, InSetExpect, bound_value, is_blank_token
from audit.tools.audit_ir import RawFact, Read, Unread, check_bounds
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, unique_point_id
from audit.tools.compare import compact
from audit.tools.layout_extractors import DetailRow
from audit.tools.measurement_formula import MeasurementFormula, MeasurementOperands
from documents.original import Original

_NA = ("NA", "N/A")
_NA_TOLERANCE = InSetExpect(allowed=_NA, case_insensitive=True)
_TYPE = InSetExpect(allowed=("CC", "SC", "AC"), case_insensitive=True)
_NUMERIC_BLANKS = ("none", "nan")
_NA_DIRECTIONS = frozenset({"nd", "gap", "flush", "nd-", "gap-", "flush-"})
_METRIC_DIRECTIONS = frozenset({"x", "y", "z", "nd"})
_DEVIATION_FIELDS = ("测量偏差值", "Centering")
_TOLERANCES = ("上公差", "下公差")
_MARKER = re.compile(r"[A-Za-z]{1,4}\d{1,4}")
_TOLERANCE_INTERVAL = MeasurementFormula(kind="tolerance_interval")
_CENTERING = MeasurementFormula(kind="centering", tolerance=Decimal("0.02"))
_RANGE = MeasurementFormula(kind="normalized_range", tolerance=Decimal("0.02"))
_EPSILON = Decimal("0.000000001")
_METRIC_LIMIT = Decimal("0.66")
_METRIC_BOUND = BoundsCriterion(unit="无量纲", lower=-_METRIC_LIMIT, upper=_METRIC_LIMIT, allowed_tokens=("", *_NA))


def _label_tokens(value: object) -> tuple[str, ...]:
    return tuple(re.findall(r"[\u4e00-\u9fff]+|[a-z0-9]+", str(value).lower()))


def _cover(evidence: ClauseEvidence) -> None:
    carrier = evidence.carrier
    sheets, scope = carrier.select_sheets(include=COVER_SHEETS)
    if not sheets:
        evidence.missing("CoverSheet页", "未找到CoverSheet工作表", scope.searched_sources, labels=COVER_SHEETS)
        return
    aliases = {}
    for field, labels in COVER_FIELDS.items():
        tokens = {_label_tokens(label) for label in labels}
        aliases[field] = tokens | {first + second for first in tokens for second in tokens}
    all_labels = set().union(*aliases.values())

    for field, keys in aliases.items():
        found_label: list[EvidenceSource] = []
        searched: list[EvidenceSource] = []
        unconfirmed: list[Unread] = []
        witness: Read[object] | None = None
        for sheet in sheets:
            is_date = field == "日期"
            max_rows = sheet.max_row if is_date else min(sheet.max_row, 12)
            searched.append(region(carrier, sheet, 1, 1, max_rows, min(sheet.max_column, 40)))
            anchor = next(label_cells(sheet, lambda raw: _label_tokens(raw) in keys, max_rows=max_rows, max_cols=40), None)
            if anchor is None:
                continue
            row, col = anchor
            label = read_cell(carrier, sheet, row, col)
            found_label.extend(fact_sources(label))
            last_row = min(sheet.max_row, row + (3 if is_date else 1))
            last_col = min(sheet.max_column, col + (0 if is_date else 6))
            for value_row in range(row + int(is_date), last_row + 1):
                first_col = col + 1 if value_row == row else max(1, col - 1)
                for value_col in range(first_col, last_col + 1):
                    value = read_cell(carrier, sheet, value_row, value_col)
                    if isinstance(value, Unread):
                        unconfirmed.append(value)
                    elif not is_blank_token(value.raw) and _label_tokens(value.raw) not in all_labels:
                        witness = value
                        break
                if witness is not None:
                    break
            if witness is not None:
                break
        if witness is not None:
            evidence.met(witness.source)
        elif unconfirmed:
            evidence.gap(field, "封面字段的候选内容尚未读清", fact_sources(*unconfirmed))
        elif found_label:
            evidence.fail(field, f"封面字段“{field}”应填写内容", f"封面字段“{field}”内容为空", (*found_label, *searched))
        else:
            evidence.missing(f"封面字段“{field}”", f"封面缺少字段“{field}”", searched, labels=COVER_FIELDS[field])


def _measurement_tables(evidence: ClauseEvidence, fields: tuple[str, ...], *, target_only: bool = False) -> Iterator[ScannedTable]:
    carrier = evidence.carrier
    sheets, scope = carrier.select_sheets(include=MEASUREMENT_SHEETS, exclude=MEASUREMENT_EXCLUDE, max_anchor_rows=320, max_anchor_cols=80)
    if not sheets and carrier.source_format == "pdf":
        candidates, _ = carrier.select_sheets(exclude=MEASUREMENT_EXCLUDE, fallback_all=True)
        sheets = same_row_header(candidates, MEASUREMENT_ALIASES, min_hits=2, max_rows=320, max_cols=80)
    if not sheets:
        evidence.missing("测量报告页", "未找到测量报告工作表", scope.searched_sources, labels=(*MEASUREMENT_SHEETS, "测点号"))
        return

    for sheet in sheets:
        applies = not target_only or any(keyword in compact(sheet.title) for keyword in MEASUREMENT_TARGETS)
        required = ("测点号", *fields) if applies else ("测点号",)
        table = read_table(carrier, sheet, MEASUREMENT_ALIASES, required, max_header_row=320, exact=("坐标X", "坐标Y", "坐标Z"))
        if evidence.table_ready(table, required, MEASUREMENT_ALIASES):
            yield table


def _table_rows(table: ScannedTable) -> Iterator[DetailRow]:
    """Keep all rows before 12 consecutive blank point-number slots."""
    last_point = table.data_start - 1
    own_header = compact(table.headers["测点号"].excerpt)
    for row in table.rows:
        if row.row_index - last_point > 12:
            break
        point = row.fields["测点号"]
        if isinstance(point, Read) and compact(point.raw) == own_header:
            # Page breaks can repeat the heading.
            last_point = row.row_index
            continue
        if isinstance(point, Unread) or isinstance(point, Read) and not is_blank_token(point.raw, blank_tokens=MEASUREMENT_BLANKS):
            last_point = row.row_index
        elif row.row_index - last_point >= 12:
            break
        yield row


def _measured_rows(
    evidence: ClauseEvidence,
    fields: tuple[str, ...],
    check: Callable[[ClauseEvidence, ScannedTable, DetailRow], None],
    *,
    target_only: bool = False,
) -> None:
    seen = False
    unknown = False
    searched: list[EvidenceSource] = []
    for table in _measurement_tables(evidence, fields, target_only=target_only):
        searched.extend(table.scope.searched_sources)
        unknown |= any(gap.scope_label == "明细表行数" for gap in table.scope.unread)
        for row in _table_rows(table):
            point = row.fields["测点号"]
            if evidence.unread("测点号", point):
                unknown = True
            if not isinstance(point, Read) or is_blank_token(point.raw, blank_tokens=MEASUREMENT_BLANKS):
                continue
            seen = True
            if target_only and not any(keyword in compact(table.sheet.title) for keyword in MEASUREMENT_TARGETS):
                evidence.met(point.source)
            else:
                check(evidence, table, row)
    if not seen and not unknown and searched and not evidence.outcomes:
        evidence.missing("测点号数据行", "测量报告中没有任何测点号数据行", searched, labels=MEASUREMENT_ALIASES["测点号"])


def _coordinates(evidence: ClauseEvidence, table: ScannedTable, row: DetailRow) -> None:
    for field in ("坐标X", "坐标Y", "坐标Z", *_TOLERANCES, "主要控制方向"):
        evidence.require(field, row.fields[field], MEASUREMENT_BLANKS)


def _na_tolerances(evidence: ClauseEvidence, table: ScannedTable, row: DetailRow) -> None:
    direction = row.fields["主要控制方向"]
    if isinstance(direction, Read) and text(direction.raw).casefold() in _NA_DIRECTIONS:
        for field in _TOLERANCES:
            evidence.allowed(field, row.fields[field], _NA_TOLERANCE)
    elif isinstance(direction, Read):
        evidence.met(*fact_sources(row.fields["测点号"], direction))
    else:
        evidence.unread("主要控制方向", direction)


def _deviations(evidence: ClauseEvidence, table: ScannedTable, row: DetailRow) -> tuple[list[Read[object]], list[Unread]] | None:
    start = table.column("测量偏差值")
    stop_role = "IQG" if "IQG" in table.headers else "Centering"
    stop = table.column(stop_role)
    if stop <= start:
        evidence.fail("测量偏差值", f"实测列应位于测量偏差值至{stop_role}之前", "实测列的位置范围无效", (table.headers["测量偏差值"], table.headers[stop_role]))
        return None

    known: list[Read[object]] = []
    unknown: list[Unread] = []
    for col in range(start, stop):
        fact = read_cell(evidence.carrier, table.sheet, row.row_index, col, inherit_merge=True)
        if isinstance(fact, Unread):
            # A written Excel error is not a measurement. A formula with no
            # value or an unread transcription could still be a measurement.
            if fact.source is None or not fact.source.excerpt.startswith("#"):
                unknown.append(fact)
        elif decimal_number(fact.raw) is not None and all(prior.source != fact.source for prior in known):
            known.append(fact)
    return known, unknown


def _has_deviation(evidence: ClauseEvidence, table: ScannedTable, row: DetailRow) -> None:
    direction = row.fields["主要控制方向"]
    if not isinstance(direction, Read):
        evidence.unread("主要控制方向", direction)
        return
    if text(direction.raw).casefold() not in _METRIC_DIRECTIONS | _NA_DIRECTIONS:
        evidence.met(*fact_sources(row.fields["测点号"], direction))
        return
    nominal = row.fields["名义值"]
    if isinstance(nominal, Read):
        number = measurement_number(nominal.raw)
        if is_blank_token(nominal.raw, blank_tokens=_NUMERIC_BLANKS) or number is not None and abs(number) < _EPSILON:
            evidence.met(nominal.source)
        else:
            evidence.fail("名义值", "该控制方向的名义值应为空或0", f"名义值为“{nominal.source.excerpt}”", (nominal.source, direction.source))
    else:
        evidence.unread("名义值", nominal)

    result = _deviations(evidence, table, row)
    if result is None:
        return
    measurements, unknown = result
    if measurements:
        evidence.met(measurements[0].source)
    elif unknown:
        evidence.gap("测量偏差值", "实测值尚未读清", fact_sources(*unknown))
    else:
        evidence.fail("测量偏差值", "至少一个零件的实测列应有数值", "该测点没有读到实测数值", fact_sources(row.fields["测点号"], row.fields["测量偏差值"]))


def _type(evidence: ClauseEvidence, table: ScannedTable, row: DetailRow) -> None:
    fact = row.fields["类型"]
    if isinstance(fact, Read) and not text(fact.raw):
        evidence.met(*fact_sources(row.fields["测点号"], fact))
    else:
        evidence.allowed("类型", fact, _TYPE)


def _markers(evidence: ClauseEvidence) -> None:
    seen = False
    searched: list[EvidenceSource] = []
    for table in _measurement_tables(evidence, ("测点图/截面",)):
        searched.extend(table.scope.searched_sources)
        rows = tuple(_table_rows(table))
        points = {}
        unknown_points = []
        for row in rows:
            point = row.fields["测点号"]
            if isinstance(point, Unread):
                unknown_points.append(point)
                evidence.unread("测点号", point)
            elif isinstance(point, Read) and not is_blank_token(point.raw, blank_tokens=MEASUREMENT_BLANKS):
                points[text(point.raw).upper()] = point.source
                seen = True
        for row in rows:
            drawn = row.fields["测点图/截面"]
            if not isinstance(drawn, Read):
                evidence.unread("测点图/截面", drawn)
                continue
            for token in dict.fromkeys(_MARKER.findall(str(drawn.raw).upper())):
                if token in points:
                    evidence.met(drawn.source, points[token])
                elif unknown_points or any(gap.scope_label == "明细表行数" for gap in table.scope.unread):
                    evidence.gap("测点图标记", f"测点号列尚未读全，无法确认标记“{token}”是否有对应行", (drawn.source,))
                else:
                    evidence.fail("测点图标记", "测点图标记应有同页测点号", f"测点图标记“{token}”未在同页测点号列找到", (drawn.source, *table.scope.searched_sources))
        if points:
            evidence.met(next(iter(points.values())), table.headers["测点图/截面"])
    if not seen and searched and not evidence.outcomes:
        evidence.missing("测点号数据行", "测量报告中没有任何测点号数据行", searched, labels=MEASUREMENT_ALIASES["测点号"])


def _range_comparison(evidence: ClauseEvidence, table: ScannedTable, row: DetailRow) -> None:
    result = _deviations(evidence, table, row)
    if result is None:
        return
    measurements, unknown = result
    if not measurements and not unknown:
        evidence.fail("测量偏差值", "该测点的实测列应有数值", "该测点没有读到实测数值", fact_sources(row.fields["测点号"], row.fields["测量偏差值"]))
    if unknown:
        evidence.gap("测量偏差值", "实测列尚未读全，无法核对全部实测值", fact_sources(*unknown))
    if not measurements:
        return

    tolerances = tuple(row.fields[field] for field in _TOLERANCES)
    for field, fact in zip(_TOLERANCES, tolerances, strict=True):
        if isinstance(fact, Read) and is_blank_token(fact.raw):
            evidence.require(field, fact)
    if any(isinstance(fact, Read) and text(fact.raw).upper() in _NA for fact in tolerances):
        for field, fact in zip(_TOLERANCES, tolerances, strict=True):
            evidence.unread(field, fact)
        evidence.met(*fact_sources(*tolerances, measurements[0]))
        return
    nominal = row.fields["名义值"]
    basis = (*tolerances, nominal)
    upper, lower, center = (_numeric_or_default(fact, default=Decimal(0) if index == 2 else None) for index, fact in enumerate(basis))
    if upper is None or lower is None or center is None:
        for field, fact, value in zip((*_TOLERANCES, "名义值"), basis, (upper, lower, center), strict=True):
            if value is None and (not isinstance(fact, Read) or not is_blank_token(fact.raw)):
                evidence.gap(field, f"“{field}”无法读成数值，不能确定公差范围", fact_sources(fact))
        return
    for fact in measurements:
        _compare_formula(evidence, "测量偏差值", fact, _TOLERANCE_INTERVAL, tolerances[0], tolerances[1], nominal)


def _compare_formula(
    evidence: ClauseEvidence,
    field: str,
    actual: RawFact[object],
    formula: MeasurementFormula,
    upper: RawFact[object],
    lower: RawFact[object],
    nominal: RawFact[object] | None = None,
    measurements: Sequence[Read[object]] = (),
) -> None:
    inputs = (upper, lower, *((nominal,) if nominal is not None else ()), *measurements)
    translated = tuple(evidence.carrier.translate_fact(fact) for fact in (actual, *inputs))
    if any(not isinstance(fact, Read) for fact in translated):
        evidence.gap(field, "计算所需的原件数值尚未读全", fact_sources(*translated))
        return
    actual, top, bottom, *other = (fact for fact in translated if isinstance(fact, Read))
    center = other.pop(0).source if nominal is not None else None
    operands = MeasurementOperands(formula=formula, upper=top.source, lower=bottom.source, nominal=center, measurements=tuple(fact.source for fact in other))
    bounds = operands.bounds()
    if bounds is None or actual.source.kind != "structure" or not operands.belongs_to(actual.source.file_version_id, actual.source.locator):
        evidence.gap(field, "缺少可逐格重算的同一测点原件数值和位置", fact_sources(*translated))
        return
    criterion = BoundsCriterion(unit="原值", lower=bounds[0], upper=bounds[1], operands=operands, require_number=True)
    proof = check_bounds(actual, criterion, point_id=unique_point_id(evidence._ids, field), field=field, rule_quote=evidence.rule_text)
    evidence.outcomes.extend(proof.outcomes)
    evidence.target_checks.extend(proof.target_checks)


def _numeric_or_default(fact: object, *, default: Decimal | None = None) -> Decimal | None:
    if not isinstance(fact, Read):
        return None
    if is_blank_token(fact.raw):
        return default
    return decimal_number(fact.raw)


def _calculation(evidence: ClauseEvidence, table: ScannedTable, row: DetailRow, *, metric: str) -> None:
    direction = row.fields["主要控制方向"]
    if not isinstance(direction, Read):
        evidence.unread("主要控制方向", direction)
        return
    point = row.fields["测点号"]
    if text(direction.raw).casefold() not in _METRIC_DIRECTIONS:
        evidence.met(*fact_sources(point, direction))
        return

    upper_fact, lower_fact = (row.fields[field] for field in _TOLERANCES)
    upper, lower = (_numeric_or_default(fact) for fact in (upper_fact, lower_fact))
    if upper is None or lower is None or upper == lower:
        unknown_limits = [fact for fact in (upper_fact, lower_fact) if isinstance(fact, Unread)]
        if unknown_limits:
            evidence.gap("上下公差", "公差尚未读清，无法确认计算条件", fact_sources(*unknown_limits))
        else:
            evidence.met(*fact_sources(point, upper_fact, lower_fact))
        return

    result = _deviations(evidence, table, row)
    if result is None:
        return
    measurements, unknown = result
    if unknown:
        evidence.gap("测量偏差值", f"未读全该行实测数值，无法核对{metric}", fact_sources(*unknown))
        return
    if not measurements:
        evidence.met(*fact_sources(point, row.fields["测量偏差值"]))
        return
    nominal = row.fields["名义值"] if metric == "Centering" else None
    if nominal is not None and _numeric_or_default(nominal, default=Decimal(0)) is None:
        evidence.gap("名义值", "名义值无法读成数值，无法核对中性值", fact_sources(nominal))
        return
    actual = row.fields[metric]
    if isinstance(actual, Read) and _numeric_or_default(actual) is None and not is_blank_token(actual.raw):
        evidence.gap(metric, f"{metric}无法读成数值", (actual.source,))
        return
    _compare_formula(evidence, metric, actual, _CENTERING if metric == "Centering" else _RANGE, upper_fact, lower_fact, nominal, measurements)


def _threshold(evidence: ClauseEvidence, table: ScannedTable, row: DetailRow, *, metric: str) -> None:
    fact = evidence.carrier.translate_fact(row.fields[metric])
    proof = check_bounds(fact, _METRIC_BOUND, point_id=f"{table.sheet.title}/{row.row_index}/{metric}", field=metric, rule_quote=evidence.rule_text)
    evidence.outcomes.extend(proof.outcomes)
    evidence.target_checks.extend(proof.target_checks)
    if isinstance(fact, Read) and (value := bound_value(str(fact.raw), _METRIC_BOUND.unit)) is not None and Decimal("0.33") < abs(value) <= _METRIC_LIMIT:
        point = row.fields["测点号"]
        if isinstance(point, Read):
            evidence.notes.append(f"测点{point.raw}（{table.sheet.title}第{row.row_index}行）{metric}绝对值大于0.33，且不超过0.66。")


def _check(doc: Original, batch: GroupContextInput, identifier: str, check: Callable[[ClauseEvidence], None]) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, identifier, PpapDocumentType.DIMENSION_MEASUREMENT_REPORT, check)


@clause("N01:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check(doc, batch, "N01:1", _cover)


@clause("N01:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check(doc, batch, "N01:2", lambda evidence: _measured_rows(evidence, ("坐标X", "坐标Y", "坐标Z", *_TOLERANCES, "主要控制方向"), _coordinates))


@clause("N01:3", formats=STANDARD_TABLE_FORMATS, field_criteria=dict.fromkeys(_TOLERANCES, ConditionalCriterion(_NA_TOLERANCE)))
def clause_3(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check(doc, batch, "N01:3", lambda evidence: _measured_rows(evidence, ("主要控制方向", *_TOLERANCES), _na_tolerances))


@clause("N01:4", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check(doc, batch, "N01:4", lambda evidence: _measured_rows(evidence, ("主要控制方向", "名义值", *_DEVIATION_FIELDS), _has_deviation))


@clause("N01:5", formats=STANDARD_TABLE_FORMATS, field_criteria={"类型": ConditionalCriterion(_TYPE)})
def clause_5(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check(doc, batch, "N01:5", lambda evidence: _measured_rows(evidence, ("类型",), _type))


@clause("N01:6", formats=STANDARD_TABLE_FORMATS)
def clause_6(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check(doc, batch, "N01:6", _markers)


@clause("N01:7", formats=STANDARD_TABLE_FORMATS, field_criteria={"测量偏差值": _TOLERANCE_INTERVAL})
def clause_7(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check(doc, batch, "N01:7", lambda evidence: _measured_rows(evidence, ("名义值", *_TOLERANCES, *_DEVIATION_FIELDS), _range_comparison, target_only=True))


@clause("N01:8", formats=STANDARD_TABLE_FORMATS, field_criteria={"Centering": _CENTERING})
def clause_8(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check(
        doc,
        batch,
        "N01:8",
        lambda evidence: _measured_rows(evidence, ("主要控制方向", "名义值", *_TOLERANCES, *_DEVIATION_FIELDS), lambda proof, table, row: _calculation(proof, table, row, metric="Centering")),
    )


@clause("N01:9", formats=STANDARD_TABLE_FORMATS, field_criteria={"Centering": _METRIC_BOUND})
def clause_9(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check(doc, batch, "N01:9", lambda evidence: _measured_rows(evidence, ("Centering",), lambda proof, table, row: _threshold(proof, table, row, metric="Centering")))


@clause("N01:10", formats=STANDARD_TABLE_FORMATS, field_criteria={"Range": _RANGE})
def clause_10(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check(
        doc,
        batch,
        "N01:10",
        lambda evidence: _measured_rows(evidence, ("主要控制方向", *_TOLERANCES, *_DEVIATION_FIELDS, "Range"), lambda proof, table, row: _calculation(proof, table, row, metric="Range")),
    )


@clause("N01:11", formats=STANDARD_TABLE_FORMATS, field_criteria={"Range": _METRIC_BOUND})
def clause_11(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check(doc, batch, "N01:11", lambda evidence: _measured_rows(evidence, ("Range",), lambda proof, table, row: _threshold(proof, table, row, metric="Range")))
