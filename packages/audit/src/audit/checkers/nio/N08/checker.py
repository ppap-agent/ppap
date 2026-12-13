"""材料、产品及分供方清单。"""

from functools import partial

from audit.checker_lib.nio.proof_shard_a import (
    SUPPLIER_ALIASES,
    SUPPLIER_EXCLUDE,
    SUPPLIER_MATERIAL_FIELDS,
    SUPPLIER_SHEETS,
    SUPPLIER_STATUS_FIELDS,
    ClauseEvidence,
    read_table,
    same_row_header,
)
from audit.clauses import clause
from audit.kinds import PpapDocumentType
from audit.proofs import DecimalPlaces, DetailRows, EachRow, ExactlyOne, InSetExpect, NonEmptyExpect, RowCondition
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, DetailLayout, open_carrier_workbook

_APPROVED = InSetExpect(allowed=("Y",), case_insensitive=True)
_TABLE = partial(open_carrier_workbook, doc_type=PpapDocumentType.SUB_SUPPLIER_LIST)


def _parts(row: EachRow) -> DetailRows:
    return DetailRows(row, ("", "/", "-", "—", "na"), (), spanning_notes=("注：", "注:", "note:", "签字", "signature"))


def _supplier_rows(carrier: CarrierWorkbook, rule: str, domain: DetailRows) -> DetailLayout:
    required = domain.row.columns
    evidence = ClauseEvidence(carrier, rule)
    bands = []
    sheets, scope = carrier.select_sheets(include=SUPPLIER_SHEETS, exclude=SUPPLIER_EXCLUDE, max_anchor_rows=20, max_anchor_cols=80)
    if not sheets:
        eligible, _ = carrier.select_sheets(exclude=SUPPLIER_EXCLUDE, fallback_all=True)
        sheets = same_row_header(eligible, SUPPLIER_ALIASES, min_hits=2, max_rows=20, max_cols=80)
    if not sheets:
        evidence.missing("材料、产品及分供方清单", "未找到有清单表头的工作表", scope.searched_sources, labels=(*SUPPLIER_SHEETS, "零件号"))
    for sheet in sheets:
        table = read_table(carrier, sheet, SUPPLIER_ALIASES, required, max_header_row=20, header_only=True)
        if not evidence.table_ready(table, required, SUPPLIER_ALIASES):
            continue
        bands.append(table.band(SUPPLIER_ALIASES["零件号"]))
    return DetailLayout(tuple(bands), tuple(evidence.outcomes))


@clause("N08:1", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=_parts(EachRow("蔚来", "零件号", ("单件重量",), DecimalPlaces(4, "numeric_cell"))))
def clause_1(carrier: CarrierWorkbook, rule: str, domain: DetailRows) -> DetailLayout:
    return _supplier_rows(carrier, rule, domain)


@clause("N08:2", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=_parts(EachRow("蔚来", "零件号", SUPPLIER_MATERIAL_FIELDS, NonEmptyExpect(blank_tokens=("-", "—")))))
def clause_2(carrier: CarrierWorkbook, rule: str, domain: DetailRows) -> DetailLayout:
    return _supplier_rows(carrier, rule, domain)


@clause(
    "N08:3",
    formats=STANDARD_TABLE_FORMATS,
    read=_TABLE,
    obligations=_parts(EachRow("蔚来", "零件号", SUPPLIER_STATUS_FIELDS, ExactlyOne("部件状态", NonEmptyExpect(blank_tokens=("N", "否", "/", "-", "NA"))))),
)
def clause_3(carrier: CarrierWorkbook, rule: str, domain: DetailRows) -> DetailLayout:
    return _supplier_rows(carrier, rule, domain)


@clause("N08:4", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=_parts(EachRow("蔚来", "零件号", ("完成PPAP",), _APPROVED, when=RowCondition(("外协-国产", "外协-进口"), NonEmptyExpect()))))
def clause_4(carrier: CarrierWorkbook, rule: str, domain: DetailRows) -> DetailLayout:
    return _supplier_rows(carrier, rule, domain)
