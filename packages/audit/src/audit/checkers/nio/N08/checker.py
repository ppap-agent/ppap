"""材料、产品及分供方清单。"""

from functools import partial

from audit.checker_lib.excel import merge_bounds
from audit.checker_lib.nio.proof_shard_a import (
    SUPPLIER_ALIASES,
    SUPPLIER_EXCLUDE,
    SUPPLIER_MATERIAL_FIELDS,
    SUPPLIER_SHEETS,
    SUPPLIER_STATUS_FIELDS,
    ClauseEvidence,
    ScannedTable,
    read_table,
    same_row_header,
    text,
)
from audit.clauses import clause
from audit.kinds import PpapDocumentType
from audit.proofs import DecimalPlaces, EachRow, ExactlyOne, InSetExpect, NonEmptyExpect, RowCondition, is_blank_token
from audit.tools.audit_ir import Read, Unread
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedRows, open_carrier_workbook
from audit.tools.layout_extractors import DetailRow

_APPROVED = InSetExpect(allowed=("Y",), case_insensitive=True)
_TABLE = partial(open_carrier_workbook, doc_type=PpapDocumentType.SUB_SUPPLIER_LIST)


def _footer_value(table: ScannedTable, row: int, value: object) -> bool:
    """A signature label or note merged across the part column is outside the records."""
    raw = text(value).casefold()
    if not (raw.startswith(("注：", "注:", "note:")) or "签字" in raw or "signature" in raw):
        return False
    _, left, _, right = merge_bounds(table.sheet, row, table.column("零件号"))
    return left < right


def _supplier_rows(carrier: CarrierWorkbook, rule: str, required: tuple[str, ...]) -> SelectedRows:
    evidence = ClauseEvidence(carrier, rule)
    rows = []
    sheets, scope = carrier.select_sheets(include=SUPPLIER_SHEETS, exclude=SUPPLIER_EXCLUDE, max_anchor_rows=20, max_anchor_cols=80)
    if not sheets:
        eligible, _ = carrier.select_sheets(exclude=SUPPLIER_EXCLUDE, fallback_all=True)
        sheets = same_row_header(eligible, SUPPLIER_ALIASES, min_hits=2, max_rows=20, max_cols=80)
    if not sheets:
        evidence.missing("材料、产品及分供方清单", "未找到有清单表头的工作表", scope.searched_sources, labels=(*SUPPLIER_SHEETS, "零件号"))
    for sheet in sheets:
        table = read_table(carrier, sheet, SUPPLIER_ALIASES, required, max_header_row=20, inherit=("零件号",))
        if not evidence.table_ready(table, required, SUPPLIER_ALIASES):
            continue
        seen_part = False
        unknown_part = False
        for row in table.rows:
            part = row.fields["零件号"]
            if isinstance(part, Unread):
                evidence.unread("零件号", part)
                unknown_part = True
            elif isinstance(part, Read) and not is_blank_token(part.raw, blank_tokens=("/", "-", "—", "NA")) and not _footer_value(table, row.row_index, part.raw):
                seen_part = True
                fields = {role: carrier.translate_fact(row.fields[role]) for role in required}
                rows.append((f"{sheet.title}!R{row.row_index}", DetailRow(row.row_index, fields, {})))
        truncated = bool(table.incomplete)
        if not seen_part and not unknown_part and not truncated:
            evidence.missing("零件号数据行", "清单中没有有效零件号的行", table.scope.searched_sources, labels=SUPPLIER_ALIASES["零件号"])
    return SelectedRows(tuple(rows), tuple(evidence.outcomes))


@clause("N08:1", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("蔚来", "零件号", ("单件重量",), DecimalPlaces(4, "numeric_cell")))
def clause_1(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _supplier_rows(carrier, rule, columns)


@clause("N08:2", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("蔚来", "零件号", SUPPLIER_MATERIAL_FIELDS, NonEmptyExpect(blank_tokens=("-", "—"))))
def clause_2(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _supplier_rows(carrier, rule, columns)


@clause(
    "N08:3",
    formats=STANDARD_TABLE_FORMATS,
    read=_TABLE,
    obligations=EachRow("蔚来", "零件号", SUPPLIER_STATUS_FIELDS, ExactlyOne("部件状态", NonEmptyExpect(blank_tokens=("N", "否", "/", "-", "NA")))),
)
def clause_3(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _supplier_rows(carrier, rule, columns)


@clause("N08:4", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("蔚来", "零件号", ("完成PPAP",), _APPROVED, when=RowCondition(("外协-国产", "外协-进口"), NonEmptyExpect())))
def clause_4(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _supplier_rows(carrier, rule, columns)
