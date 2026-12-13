"""Risks observations and coverage."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_lib.nio.proof_shard_c import PFMEA_CHANGE_SHEETS, PFMEA_HEADINGS, cell, find_label, header_fact, normalize_key, pfmea_header_value, pfmea_sheet, span, workbook
from audit.checker_lib.report_headers import absent_header
from audit.kernel.process_register import Proof
from audit.proofs import ReadScope, RowDimensions
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    FormValue,
    HistoryColumn,
    SelectedRows,
    rating_rows,
)
from audit.tools.layout_extractors import DetailRow, WorksheetFacts


def _ratings(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    sheet = pfmea_sheet(carrier)
    detail, rating = columns
    aliases = ("失效影响", "失效影响（fe）") if detail == "失效影响" else ("现行探测控制", "探测措施")
    content = find_label(sheet, aliases) if sheet is not None else None
    score = find_label(sheet, (rating,)) if sheet is not None else None
    if sheet is None or content is None or score is None:
        missing = "PFMEA工作表" if sheet is None else detail if content is None else rating
        proof = Proof(carrier, rule, f"填写“{detail}”及对应的“{rating}”")
        proof.miss(f"缺少“{missing}”", span(carrier, sheet) if sheet is not None else carrier.file_scope())
        return SelectedRows((), tuple(proof.outcomes))
    return rating_rows(carrier, sheet, columns, content, score, span(carrier, sheet))


def headers(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    sheet = pfmea_sheet(carrier)
    if sheet is None:
        return absent_header(carrier, roles)
    scope = ReadScope(total=1, checked=1, searched_sources=(span(carrier, sheet),))
    return {role: header_fact(value, role, PFMEA_HEADINGS, scope) if (value := pfmea_header_value(carrier, sheet, PFMEA_HEADINGS[role])) else MissingSlot(scope) for role in roles}


def revisions(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, FormValue]:
    sheet = pfmea_sheet(carrier)
    history = next((s for s in workbook(carrier).worksheets if any(key in normalize_key(s.title) for key in PFMEA_CHANGE_SHEETS)), None)
    if sheet is None or history is None:
        return dict(absent_header(carrier, roles))
    date_label = find_label(history, ("修订日期", "日期", "date", "时间", "time"))
    if date_label is None:
        return dict(absent_header(carrier, roles, ReadScope(total=1, checked=1, searched_sources=(span(carrier, history),))))
    header_row, column = date_label
    dates: list[RawFact[Any]] = []
    for number in range(header_row + 1, history.max_row + 1):
        value = cell(carrier, history, number, column)
        dates.append(Unread("履历日期无法读取", value.source) if value.unread else Read(value.raw, value.source))
    scope = ReadScope(total=len(dates), checked=len(dates), searched_sources=(span(carrier, history, left=column, right=column),))
    header = ReadScope(total=1, checked=1, searched_sources=(span(carrier, sheet),))
    entries = tuple(dates)
    result: dict[str, FormValue] = {}
    for role in roles:
        actual = pfmea_header_value(carrier, sheet, PFMEA_HEADINGS[role])
        target = header_fact(actual, role, PFMEA_HEADINGS, header) if actual else MissingSlot(header)
        result[role] = HistoryColumn(target, entries, scope)
    return result


def dimensions(carrier: CarrierWorkbook, rule: str, each: RowDimensions) -> SelectedRows:
    field = each.field
    sheet = pfmea_sheet(carrier)
    heading = find_label(sheet, (field, "过程项目的功能", *each.prefix_headers)) if sheet is not None else None
    if heading is None or sheet is None:
        proof = Proof(carrier, rule, f"填写“{field}”列")
        proof.miss(f"PFMEA工作表中缺少{field}字段", span(carrier, sheet) if sheet is not None else carrier.file_scope())
        return SelectedRows((), tuple(proof.outcomes))
    header, col = heading
    grid = WorksheetFacts(sheet, carrier.file_version_id, carrier.uncomputed)
    rows = tuple((f"{field}-{row}", DetailRow(row, {field: grid.read(row, col)}, {})) for row in pfmea_detail_numbers(sheet, header))
    scope = ReadScope(total=1, checked=1, searched_sources=(span(carrier, sheet, left=col, right=col),))
    return SelectedRows(rows, scope=scope, header={field: grid.read(header, col)})


def pfmea_detail_numbers(sheet: Worksheet, header: int) -> Iterator[int]:
    # An occupied record before the first written function is still an obligation.
    empty = 0
    started = False
    for number in range(header + 1, sheet.max_row + 1):
        if any(value is not None and str(value).strip() for row in sheet.iter_rows(min_row=number, max_row=number, values_only=True) for value in row):
            empty = 0
            started = True
            yield number
        elif started:
            empty += 1
            if empty == 40:
                break
