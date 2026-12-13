"""全功能检验报告。"""

import re
from collections.abc import Iterator
from decimal import Decimal
from functools import partial
from typing import Any

from audit.checker_lib.excel import merge_bounds, read_cell
from audit.checker_lib.nio.proof_shard_a import (
    COVER_FIELDS,
    COVER_SHEETS,
    MEASUREMENT_ALIASES,
    MEASUREMENT_EXCLUDE,
    MEASUREMENT_SHEETS,
    MEASUREMENT_TARGETS,
    ClauseEvidence,
    ScannedTable,
    label_cells,
    read_table,
    region,
    same_row_header,
)
from audit.clauses import clause
from audit.evidence import resolve
from audit.kinds import PpapDocumentType
from audit.models import EvidenceSource, ExcelCell
from audit.proofs import ColumnReferences, EachRow, FormFields, InSetExpect, MagnitudeLimit, NonEmptyExpect, ReadScope, RowCondition, RowMeasurements, SampleRequired, is_blank_token
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedRows, open_carrier_workbook
from audit.tools.compare import compact
from audit.tools.layout_extractors import DetailRow
from audit.tools.measurement_formula import MeasurementFormula
from audit.tools.measurement_proofs import ReferenceTable, SampleRow, SelectedReferences, SelectedSeries

_TABLE = partial(open_carrier_workbook, doc_type=PpapDocumentType.DIMENSION_MEASUREMENT_REPORT)
_KEY = "测点号"
_NA_DIRECTIONS = ("ND", "Gap", "Flush", "ND-", "Gap-", "Flush-")
_METRIC_DIRECTIONS = InSetExpect(allowed=("X", "Y", "Z", "ND"), case_insensitive=True)
_TOLERANCES = ("上公差", "下公差")
_LIMIT = MagnitudeLimit(maximum=Decimal("0.66"), warn_above=Decimal("0.33"), allowed_tokens=("", "NA", "N/A"))


def _label_tokens(value: object) -> tuple[str, ...]:
    return tuple(re.findall(r"[\u4e00-\u9fff]+|[a-z0-9]+", str(value).lower()))


@clause("N01:1", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=FormFields("蔚来", dict.fromkeys(COVER_FIELDS, NonEmptyExpect())))
def clause_1(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    sheets, scope = carrier.select_sheets(include=COVER_SHEETS)
    result: dict[str, RawFact[Any]] = {}
    aliases = {}
    for field in roles:
        labels = COVER_FIELDS[field]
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
            if isinstance(label, Unread):
                unconfirmed.append(label)
                continue
            found_label.append(label.source)
            last_row = min(sheet.max_row, row + (3 if is_date else 1))
            last_col = min(sheet.max_column, col + (0 if is_date else 6))
            for value_row in range(row + int(is_date), last_row + 1):
                first_col = col + 1 if value_row == row else max(1, col - 1)
                for value_col in range(first_col, last_col + 1):
                    value = read_cell(carrier, sheet, value_row, value_col)
                    if isinstance(value, Unread):
                        unconfirmed.append(value)
                    elif not is_blank_token(value.raw) and _label_tokens(value.raw) not in all_labels:
                        witness = Read(value.raw, value.source, label.source)
                        break
                if witness is not None:
                    break
            if witness is not None:
                break

        if witness:
            result[field] = witness
        elif unconfirmed:
            result[field] = unconfirmed[0]
        elif carrier.source_format == "pdf" and (not (written := compact("".join(carrier.page_texts()))) or any(compact(label_name) in written for label_name in COVER_FIELDS[field])):
            result[field] = Unread(f"转换结果不足以确认封面{field}缺项", next(iter(found_label or searched or scope.searched_sources), None))
        else:
            result[field] = MissingSlot(ReadScope(total=len(sheets), checked=len(sheets), searched_sources=tuple(found_label + searched) or scope.searched_sources))
    return result


def _measurement_tables(evidence: ClauseEvidence, columns: tuple[str, ...], targets: tuple[str, ...] = ()) -> Iterator[ScannedTable]:
    carrier = evidence.carrier
    sheets, scope = carrier.select_sheets(include=MEASUREMENT_SHEETS, exclude=MEASUREMENT_EXCLUDE, max_anchor_rows=320, max_anchor_cols=80)
    if not sheets and carrier.source_format == "pdf":
        candidates, _ = carrier.select_sheets(exclude=MEASUREMENT_EXCLUDE, fallback_all=True)
        sheets = same_row_header(candidates, MEASUREMENT_ALIASES, min_hits=2, max_rows=320, max_cols=80)
    if not sheets:
        evidence.missing("测量报告页", "未找到测量报告工作表", scope.searched_sources, labels=(*MEASUREMENT_SHEETS, "测点号"))
        return

    for sheet in sheets:
        applies = not targets or any(keyword in compact(sheet.title) for keyword in targets)
        required = columns if applies else ("测点号",)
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
        if isinstance(point, Unread) or isinstance(point, Read) and not is_blank_token(point.raw):
            last_point = row.row_index
        elif row.row_index - last_point >= 12:
            break
        yield row


def _points(evidence: ClauseEvidence, columns: tuple[str, ...], targets: tuple[str, ...] = ()) -> Iterator[tuple[ScannedTable, str, DetailRow]]:
    searched: list[EvidenceSource] = []
    seen = False
    for table in _measurement_tables(evidence, columns, targets):
        searched.extend(table.scope.searched_sources)
        for row in _table_rows(table):
            key = row.fields[_KEY]
            if evidence.unread(_KEY, key) or not isinstance(key, Read) or is_blank_token(key.raw):
                continue
            seen = True
            if targets and not any(word in compact(table.sheet.title) for word in targets):
                evidence.met(key.source)
                continue
            fields = {name: evidence.carrier.translate_fact(row.fields[name]) for name in columns}
            yield table, f"{table.sheet.title}/第{row.row_index}行", DetailRow(row.row_index, fields, row.units)
    if not seen and searched and not evidence.outcomes:
        evidence.missing("测点号数据行", "测量报告中没有任何测点号数据行", searched, labels=MEASUREMENT_ALIASES[_KEY])


def _rows(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    evidence = ClauseEvidence(carrier, rule)
    rows = tuple((point, row) for _, point, row in _points(evidence, columns))
    return SelectedRows(rows, tuple(evidence.outcomes))


def _series(carrier: CarrierWorkbook, rule: str, each: RowMeasurements) -> SelectedSeries:
    evidence = ClauseEvidence(carrier, rule)
    rows = []
    for table, point, row in _points(evidence, each.columns, each.target_sheets):
        key = row.fields[_KEY]
        if not isinstance(key, Read):
            evidence.unread(_KEY, key)
            continue
        start = table.column("测量偏差值")
        end = "IQG" if "IQG" in table.headers else "Centering"
        stop = table.column(end)
        if stop <= start:
            evidence.fail("测量偏差值", f"实测列应位于测量偏差值至{end}之前", "实测列的位置范围无效", (table.headers["测量偏差值"], table.headers[end]))
            continue
        samples = []
        anchors = set()
        for column in range(start, stop):
            top, left, *_ = merge_bounds(table.sheet, row.row_index, column)
            if (top, left) in anchors:
                continue
            anchors.add((top, left))
            fact = read_cell(carrier, table.sheet, top, left)
            if isinstance(fact, Unread) and fact.source and isinstance(fact.source.locator, ExcelCell):
                # Only native error results are excluded from numeric samples. An uncomputed formula is still open.
                if resolve(carrier.doc.snapshot, fact.source.locator).excel_error is not None:
                    continue
            samples.append(fact)
        rows.append(SampleRow(point, key, row, tuple(samples)))
    return SelectedSeries(tuple(rows), tuple(evidence.outcomes))


@clause("N01:2", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("蔚来", _KEY, ("坐标X", "坐标Y", "坐标Z", *_TOLERANCES, "主要控制方向"), NonEmptyExpect()))
def clause_2(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _rows(carrier, rule, columns)


@clause(
    "N01:3",
    formats=STANDARD_TABLE_FORMATS,
    read=_TABLE,
    obligations=EachRow(
        "蔚来", _KEY, _TOLERANCES, InSetExpect(allowed=("NA", "N/A"), case_insensitive=True), when=RowCondition(("主要控制方向",), InSetExpect(allowed=_NA_DIRECTIONS, case_insensitive=True))
    ),
)
def clause_3(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _rows(carrier, rule, columns)


@clause("N01:4", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=RowMeasurements("蔚来", SampleRequired(InSetExpect(allowed=("X", "Y", "Z", *_NA_DIRECTIONS), case_insensitive=True))))
def clause_4(carrier: CarrierWorkbook, rule: str, each: RowMeasurements) -> SelectedSeries:
    return _series(carrier, rule, each)


@clause(
    "N01:5",
    formats=STANDARD_TABLE_FORMATS,
    read=_TABLE,
    obligations=EachRow("蔚来", _KEY, ("类型",), InSetExpect(allowed=("CC", "SC", "AC"), case_insensitive=True), when=RowCondition(("类型",), NonEmptyExpect())),
)
def clause_5(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _rows(carrier, rule, columns)


@clause("N01:6", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=ColumnReferences("蔚来", _KEY, "测点图/截面", re.compile(r"[A-Za-z]{1,4}\d{1,4}")))
def clause_6(carrier: CarrierWorkbook, rule: str, each: ColumnReferences) -> SelectedReferences:
    evidence = ClauseEvidence(carrier, rule)
    tables = []
    searched: list[EvidenceSource] = []
    seen = False
    for table in _measurement_tables(evidence, (each.key, each.field)):
        searched.extend(table.scope.searched_sources)
        rows = tuple(_table_rows(table))
        seen |= any(not isinstance(key := row.fields[each.key], Read) or not is_blank_token(key.raw) for row in rows)
        tables.append(ReferenceTable(rows, table.headers[each.field], table.scope.searched_sources, bool(table.incomplete)))
    if not seen and searched and not evidence.outcomes:
        evidence.missing("测点号数据行", "测量报告中没有任何测点号数据行", searched, labels=MEASUREMENT_ALIASES[each.key])
    return SelectedReferences(tuple(tables), tuple(evidence.outcomes))


@clause("N01:7", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=RowMeasurements("蔚来", MeasurementFormula(kind="tolerance_interval"), target_sheets=MEASUREMENT_TARGETS))
def clause_7(carrier: CarrierWorkbook, rule: str, each: RowMeasurements) -> SelectedSeries:
    return _series(carrier, rule, each)


@clause("N01:8", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=RowMeasurements("蔚来", MeasurementFormula(kind="centering", tolerance=Decimal("0.02")), directions=_METRIC_DIRECTIONS))
def clause_8(carrier: CarrierWorkbook, rule: str, each: RowMeasurements) -> SelectedSeries:
    return _series(carrier, rule, each)


@clause("N01:9", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("蔚来", _KEY, ("Centering",), _LIMIT))
def clause_9(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _rows(carrier, rule, columns)


@clause(
    "N01:10", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=RowMeasurements("蔚来", MeasurementFormula(kind="normalized_range", tolerance=Decimal("0.02")), directions=_METRIC_DIRECTIONS)
)
def clause_10(carrier: CarrierWorkbook, rule: str, each: RowMeasurements) -> SelectedSeries:
    return _series(carrier, rule, each)


@clause("N01:11", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("蔚来", _KEY, ("Range",), _LIMIT))
def clause_11(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _rows(carrier, rule, columns)
