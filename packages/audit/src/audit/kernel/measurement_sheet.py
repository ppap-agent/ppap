"""Measurements observations and coverage."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_lib.excel import merge_bounds, read_cell
from audit.checker_lib.nio.proof_shard_a import COVER_FIELDS, COVER_SHEETS, MEASUREMENT_ALIASES, MEASUREMENT_EXCLUDE, MEASUREMENT_SHEETS, label_cells, region
from audit.evidence import resolve
from audit.kernel.measurement_grid import ClauseEvidence
from audit.kernel.measurement_proofs import ReferenceTable, SampleRow, SelectedReferences, SelectedSeries
from audit.models import EvidenceSource, ExcelCell
from audit.proofs import ColumnReferences, PointOutcome, ReadScope, RowMeasurements, ScopeDefect, StructuralPrerequisite, Undetermined, Violated, is_blank_token
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.carrier_proofs import CarrierWorkbook, ScannedTable, SelectedRows, block_on_prerequisite, block_on_scope_outcome, read_table, same_row_header
from audit.tools.compare import compact
from audit.tools.layout_extractors import DetailRow, MissingTableHeader, header_failure

_KEY = "测点号"


def _label_tokens(value: object) -> tuple[str, ...]:
    return tuple(re.findall(r"[\u4e00-\u9fff]+|[a-z0-9]+", str(value).lower()))


def _measurement_tables(evidence: ClauseEvidence, columns: tuple[str, ...], targets: tuple[str, ...] = (), prerequisite: StructuralPrerequisite | None = None) -> Iterator[ScannedTable]:
    carrier = evidence.carrier
    sheets, scope = carrier.select_sheets(include=MEASUREMENT_SHEETS, exclude=MEASUREMENT_EXCLUDE, max_anchor_rows=320, max_anchor_cols=80)
    if not sheets and carrier.source_format == "pdf":
        candidates, _ = carrier.select_sheets(exclude=MEASUREMENT_EXCLUDE, fallback_all=True)
        sheets = same_row_header(candidates, MEASUREMENT_ALIASES, min_hits=2, max_rows=320, max_cols=80)
    if not sheets:
        evidence.missing("测量报告页", "未找到测量报告工作表", scope.searched_sources, labels=(*MEASUREMENT_SHEETS, "测点号"))
        if prerequisite and prerequisite.sheet_clause_id and isinstance(outcome := evidence.outcomes[-1], (Violated, Undetermined)):
            evidence.outcomes[-1] = block_on_prerequisite(outcome, dependency_clause_id=prerequisite.sheet_clause_id, dependency_point_id=prerequisite.sheet_point_id)
        return

    def read(sheet: Worksheet, required: tuple[str, ...]) -> ScannedTable:
        return read_table(carrier, sheet, MEASUREMENT_ALIASES, required, max_header_row=320, exact=("坐标X", "坐标Y", "坐标Z"))

    def owner_headers(required: tuple[str, ...]) -> Iterator[tuple[str, tuple[tuple[str, ...], PointOutcome]]]:
        owner = ClauseEvidence(carrier, evidence.rule_text)
        for sheet in sheets:
            table = read(sheet, required)
            failure = header_failure(table.scope)
            if not owner.table_ready(table, required, MEASUREMENT_ALIASES) and isinstance(failure, MissingTableHeader):
                yield sheet.title, (failure.missing, owner.outcomes[-1])

    owners = None
    for sheet in sheets:
        applies = not targets or any(keyword in compact(sheet.title) for keyword in targets)
        required = columns if applies else ("测点号",)
        table = read(sheet, required)
        if evidence.table_ready(table, required, MEASUREMENT_ALIASES):
            yield table
        elif prerequisite and prerequisite.table_clause_id and prerequisite.table_columns and isinstance(failure := header_failure(table.scope), MissingTableHeader):
            if owners is None:
                owners = dict(owner_headers(prerequisite.table_columns))
            if (owner := owners.get(sheet.title)) and set(failure.missing) <= set(owner[0]):
                evidence.outcomes[-1] = block_on_scope_outcome(evidence.outcomes[-1], owner[1], prerequisite.table_clause_id)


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


def _points(evidence: ClauseEvidence, columns: tuple[str, ...], targets: tuple[str, ...] = (), prerequisite: StructuralPrerequisite | None = None) -> Iterator[tuple[ScannedTable, str, DetailRow]]:
    searched: list[EvidenceSource] = []
    seen = False
    for table in _measurement_tables(evidence, columns, targets, prerequisite):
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
        _missing_rows(evidence, searched, prerequisite)


def _missing_rows(evidence: ClauseEvidence, searched: list[EvidenceSource], prerequisite: StructuralPrerequisite | None) -> None:
    evidence.missing("测点号数据行", "测量报告中没有任何测点号数据行", searched, labels=MEASUREMENT_ALIASES[_KEY])
    if prerequisite and prerequisite.rows_clause_id and prerequisite.table_columns and isinstance(evidence.outcomes[-1], Violated):
        owner = _rows(evidence.carrier, evidence.rule_text, prerequisite.table_columns)
        point = prerequisite.rows_point_id or "测点号数据行"
        for outcome in owner.layout:
            if isinstance(outcome, Violated) and isinstance(outcome.defect, ScopeDefect) and outcome.defect.point_id == point:
                evidence.outcomes[-1] = block_on_scope_outcome(evidence.outcomes[-1], outcome, prerequisite.rows_clause_id)


def _rows(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...], prerequisite: StructuralPrerequisite | None = None) -> SelectedRows:
    evidence = ClauseEvidence(carrier, rule)
    rows = tuple((point, row) for _, point, row in _points(evidence, columns, prerequisite=prerequisite))
    return SelectedRows(rows, tuple(evidence.outcomes))


def _series(carrier: CarrierWorkbook, rule: str, each: RowMeasurements, prerequisite: StructuralPrerequisite | None = None) -> SelectedSeries:
    evidence = ClauseEvidence(carrier, rule)
    rows = []
    for table, point, row in _points(evidence, each.columns, each.target_sheets, prerequisite):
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


def cover(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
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


def references(carrier: CarrierWorkbook, rule: str, each: ColumnReferences, prerequisite: StructuralPrerequisite | None = None) -> SelectedReferences:
    evidence = ClauseEvidence(carrier, rule)
    tables = []
    searched: list[EvidenceSource] = []
    seen = False
    for table in _measurement_tables(evidence, (each.key, each.field), prerequisite=prerequisite):
        searched.extend(table.scope.searched_sources)
        rows = tuple(_table_rows(table))
        seen |= any(not isinstance(key := row.fields[each.key], Read) or not is_blank_token(key.raw) for row in rows)
        tables.append(ReferenceTable(rows, table.headers[each.field], table.scope.searched_sources, bool(table.incomplete)))
    if not seen and searched and not evidence.outcomes:
        _missing_rows(evidence, searched, prerequisite)
    return SelectedReferences(tuple(tables), tuple(evidence.outcomes))
