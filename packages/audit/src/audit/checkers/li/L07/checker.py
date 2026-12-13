"""PFMEA header, risk analysis and links to the process flow diagram."""

from functools import partial
from typing import Any

from audit.checker_lib.li.proof_shard_c import (
    FLOW_REVIEW,
    PFMEA,
    PFMEA_FIELDS,
    RATING_REQUIRED,
    Proof,
    first_sheet,
    flow_comparison,
    pfmea_dates,
    pfmea_detail,
    process_headers,
    require_rows,
)
from audit.checker_lib.report_headers import required, revision_dates
from audit.clauses import PreparedProof, SearchInput, clause
from audit.proofs import ClauseProof, ManualComparison, RowDimensions, RowRating
from audit.tools.audit_ir import RawFact
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, FormValue, SelectedRows, open_carrier_workbook, rating_rows
from audit.tools.layout_extractors import DetailRow
from audit.tools.pfmea_scores import DIMENSIONS, PfmeaScoreFormula

_HEADER = tuple(name for name in PFMEA_FIELDS if name != "代码")


@clause("L07:1", formats=STANDARD_TABLE_FORMATS, read=partial(open_carrier_workbook, doc_type=PFMEA), obligations=required("理想", _HEADER, ("none", "nan", "na")))
def clause_1(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return process_headers(carrier, roles, PFMEA)


@clause("L07:2", formats=STANDARD_TABLE_FORMATS, read=partial(open_carrier_workbook, doc_type=PFMEA), obligations=revision_dates("理想", blanks=("NA",)))
def clause_2(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, FormValue]:
    return pfmea_dates(carrier, roles)


@clause(
    "L07:3", formats=STANDARD_TABLE_FORMATS, obligations=ManualComparison("理想", ("过程步骤",), ("工序号", "工序名称"), "请核对过程流程图中的工序名称与 PFMEA 中的过程步骤是否一致。", FLOW_REVIEW)
)
def clause_3(query: SearchInput[ManualComparison]) -> ClauseProof | PreparedProof:
    return flow_comparison(query)


@clause("L07:4", formats=STANDARD_TABLE_FORMATS, read=partial(open_carrier_workbook, doc_type=PFMEA), obligations=RowDimensions("理想", "过程项功能", DIMENSIONS))
def clause_4(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    proof = Proof(carrier, rule)
    (field,) = columns
    sheet = first_sheet(proof, PFMEA, unique=True)
    if sheet is None or (table := pfmea_detail(proof, sheet, columns, anchor=field)) is None or not require_rows(proof, table, field):
        return SelectedRows((), tuple(proof.outcomes))
    return SelectedRows(tuple((f"{field}-{row}", DetailRow(row, {field: table.fact(row, field)}, {})) for row in table.rows))


@clause(
    "L07:5",
    formats=STANDARD_TABLE_FORMATS,
    obligations=ManualComparison(
        "理想",
        ("过程步骤", "特殊特性"),
        ("工序号", "工序名称", "特性类别"),
        "请按工序名称找到 PFMEA 中对应的过程步骤，核对流程图特性类别为【G】或【Z】的各行与 PFMEA 的特殊特性标记是否一致。",
        FLOW_REVIEW,
    ),
)
def clause_5(query: SearchInput[ManualComparison]) -> ClauseProof | PreparedProof:
    return flow_comparison(query)


def _ratings(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    proof = Proof(carrier, rule)
    sheet = first_sheet(proof, PFMEA, unique=True)
    if sheet is None or (table := pfmea_detail(proof, sheet, columns)) is None:
        return SelectedRows((), tuple(proof.outcomes))
    return rating_rows(carrier, sheet.ws, columns, table.headers[columns[0]], table.headers[columns[1]], table.area)


@clause(
    "L07:6",
    formats=STANDARD_TABLE_FORMATS,
    read=partial(open_carrier_workbook, doc_type=PFMEA),
    obligations=RowRating("理想", PfmeaScoreFormula.MAX_NAMED_DIMENSIONS, RATING_REQUIRED, "written_description"),
)
def clause_6(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _ratings(carrier, rule, columns)


@clause(
    "L07:7",
    formats=STANDARD_TABLE_FORMATS,
    read=partial(open_carrier_workbook, doc_type=PFMEA),
    obligations=RowRating("理想", PfmeaScoreFormula.MIN_BRACKETED_MEASURES, RATING_REQUIRED, "written_description"),
)
def clause_7(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _ratings(carrier, rule, columns)
