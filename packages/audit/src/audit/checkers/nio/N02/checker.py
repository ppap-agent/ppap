"""PFMEA header, scores, and process-chain checks."""

from functools import partial
from typing import Any

from audit.checker_lib.nio.proof_shard_c import (
    BLANKS,
    PFMEA,
    PFMEA_CHANGE_SHEETS,
    PFMEA_HEADINGS,
    Proof,
    cell,
    find_label,
    header_fact,
    normalize_key,
    operation_tables,
    pfmea_detail_numbers,
    pfmea_header_value,
    pfmea_sheet,
    span,
    workbook,
)
from audit.checker_lib.report_headers import absent_header, required, revision_dates
from audit.clauses import clause
from audit.contracts import GroupContextInput
from audit.proofs import NonEmptyExpect, OperationCoverage, ReadScope, RowDimensions, RowRating
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.carrier_proofs import (
    STANDARD_TABLE_FORMATS,
    CarrierWorkbook,
    FormValue,
    HistoryColumn,
    SelectedOperations,
    SelectedRows,
    open_carrier_workbook,
    rating_rows,
)
from audit.tools.layout_extractors import DetailRow, WorksheetFacts
from audit.tools.pfmea_scores import PfmeaScoreFormula

_RATING_REQUIRED = NonEmptyExpect(blank_tokens=BLANKS)
_DIMENSIONS = RowDimensions("蔚来", "过程项功能", (("内部", "工厂内", "厂内"), ("客户工厂", "主机厂", "OEM", "顾客工厂"), ("最终用户", "终端用户", "消费者")), ("过程名称的功能", "过程步骤的功能"))


@clause("N02:1", formats=STANDARD_TABLE_FORMATS, read=partial(open_carrier_workbook, doc_type=PFMEA), obligations=required("蔚来", tuple(PFMEA_HEADINGS), BLANKS))
def clause_1(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    sheet = pfmea_sheet(carrier)
    if sheet is None:
        return absent_header(carrier, roles)
    scope = ReadScope(total=1, checked=1, searched_sources=(span(carrier, sheet),))
    return {role: header_fact(value, role, PFMEA_HEADINGS, scope) if (value := pfmea_header_value(carrier, sheet, PFMEA_HEADINGS[role])) else MissingSlot(scope) for role in roles}


@clause("N02:2", formats=STANDARD_TABLE_FORMATS, read=partial(open_carrier_workbook, doc_type=PFMEA), obligations=revision_dates("蔚来"))
def clause_2(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, FormValue]:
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


@clause("N02:3", formats=STANDARD_TABLE_FORMATS, read=partial(open_carrier_workbook, doc_type=PFMEA), obligations=_DIMENSIONS)
def clause_3(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    (field,) = columns
    sheet = pfmea_sheet(carrier)
    heading = find_label(sheet, (field, "过程项目的功能", *_DIMENSIONS.prefix_headers)) if sheet is not None else None
    if heading is None or sheet is None:
        proof = Proof(carrier, rule, f"填写“{field}”列")
        proof.miss(f"PFMEA工作表中缺少{field}字段", span(carrier, sheet) if sheet is not None else carrier.file_scope())
        return SelectedRows((), tuple(proof.outcomes))
    header, col = heading
    grid = WorksheetFacts(sheet, carrier.file_version_id, carrier.uncomputed)
    rows = tuple((f"{field}-{row}", DetailRow(row, {field: grid.read(row, col)}, {})) for row in pfmea_detail_numbers(sheet, header))
    scope = ReadScope(total=1, checked=1, searched_sources=(span(carrier, sheet, left=col, right=col),))
    return SelectedRows(rows, scope=scope, header={field: grid.read(header, col)})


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


@clause("N02:4", formats=STANDARD_TABLE_FORMATS, read=partial(open_carrier_workbook, doc_type=PFMEA), obligations=RowRating("蔚来", PfmeaScoreFormula.MAX_SEVERITY, _RATING_REQUIRED, "either_field"))
def clause_4(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _ratings(carrier, rule, columns)


@clause("N02:5", formats=STANDARD_TABLE_FORMATS, read=partial(open_carrier_workbook, doc_type=PFMEA), obligations=RowRating("蔚来", PfmeaScoreFormula.MIN_DETECTION, _RATING_REQUIRED, "either_field"))
def clause_5(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _ratings(carrier, rule, columns)


@clause("N02:6", formats=STANDARD_TABLE_FORMATS, read=partial(open_carrier_workbook, doc_type=PFMEA), obligations=OperationCoverage("蔚来", "PFMEA"))
def clause_6(carrier: CarrierWorkbook, batch: GroupContextInput, rule: str, each: OperationCoverage) -> SelectedOperations:
    return operation_tables(carrier, batch, rule, each)


@clause(
    "N02:7",
    formats=STANDARD_TABLE_FORMATS,
    read=partial(open_carrier_workbook, doc_type=PFMEA),
    obligations=OperationCoverage("蔚来", "PFMEA", marks=(frozenset({"CC", "SC"}), frozenset({"CC", "SC", "KPC", "KCC"}))),
)
def clause_7(carrier: CarrierWorkbook, batch: GroupContextInput, rule: str, each: OperationCoverage) -> SelectedOperations:
    return operation_tables(carrier, batch, rule, each)
