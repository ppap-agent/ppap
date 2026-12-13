"""Li Auto supplier list."""

from functools import partial

from audit.checker_lib.li.proof_shard_a import (
    MATERIAL_FIELDS,
    SUPPLIER,
    SUPPLIER_SIGNATURE_LABELS,
    SUPPLIER_STATUS,
    Findings,
    Grid,
    compact,
    header_search,
)
from audit.clauses import clause
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell
from audit.proofs import DecimalPlaces, DetailRows, EachRow, ExactlyOne, InSetExpect, NonEmptyExpect, ReadScope, RowCondition
from audit.tools.audit_ir import Read
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, DetailBand, DetailLayout, open_carrier_workbook

_DOC_TYPE = PpapDocumentType.SUB_SUPPLIER_LIST
_PART = "零件号"
_PPAP = "完成PPAP"
_APPROVED = InSetExpect(allowed=("Y",), case_insensitive=True)


def _main_grids(carrier: CarrierWorkbook) -> tuple[list[Grid], ReadScope]:
    sheets, scope = carrier.select_sheets(exclude=SUPPLIER.excluded, fallback_all=True)
    named = {sheet.title for sheet in sheets if any(term in compact(sheet.title).lower() for term in SUPPLIER.titles)}
    candidates = [Grid(carrier, sheet) for sheet in sheets]
    grids = []
    for grid in candidates:
        if grid.sheet.title in named:
            grids.append(grid)
        elif (table := grid.table(SUPPLIER)) is not None:
            # An additional main sheet can use a part name as its tab title. Identify it by the supplier-list fields.
            if not named or _PART in table.columns and (_PPAP in table.columns or {"外协-国产", "外协-进口"} <= table.columns.keys()):
                grids.append(grid)
    return grids, scope if grids else header_search(candidates, SUPPLIER)


_TABLE = partial(open_carrier_workbook, doc_type=_DOC_TYPE)


def _supplier(row: EachRow, *, continuations: bool = False) -> DetailRows:
    return DetailRows(row, ("", "/", "-", "na"), SUPPLIER_SIGNATURE_LABELS, "after_first" if continuations else "keyed", notes=("注：", "note:"))


def _layout(carrier: CarrierWorkbook, rule: str, domain: DetailRows) -> DetailLayout:
    columns = domain.row.columns
    findings = Findings(carrier, rule)
    grids, scope = _main_grids(carrier)
    if not grids:
        findings.missing("主表", "未找到材料产品及分供清单主表", scope.searched_sources, SUPPLIER.titles)
    bands = []
    for grid in grids:
        table = findings.require_table(grid, SUPPLIER, columns)
        if table is None:
            continue
        headers = {role: grid.cell(*table.columns[role]) for role in columns}
        for role, label in headers.items():
            if carrier.source_format == "pdf" and isinstance(label, Read) and isinstance(label.source.locator, ExcelCell):
                printed = carrier.printed_cell(label.source.locator)
                if printed and any(compact(alias).casefold() in compact(printed.excerpt).casefold() for alias in SUPPLIER.aliases[role]):
                    headers[role] = Read(printed.excerpt, printed)
        bands.append(DetailBand(grid.sheet, table.header, table.columns, (*SUPPLIER.aliases[_PART], "Part No.", "Component Number"), headers))
    return DetailLayout(tuple(bands), tuple(findings.outcomes))


@clause("L04:1", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=_supplier(EachRow("理想", "零件号", ("单件重量",), DecimalPlaces(4, "numeric_cell"))))
def clause_1(carrier: CarrierWorkbook, rule: str, domain: DetailRows) -> DetailLayout:
    return _layout(carrier, rule, domain)


@clause("L04:2", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=_supplier(EachRow("理想", "零件号", MATERIAL_FIELDS, NonEmptyExpect(blank_tokens=("-", "—")))))
def clause_2(carrier: CarrierWorkbook, rule: str, domain: DetailRows) -> DetailLayout:
    return _layout(carrier, rule, domain)


@clause(
    "L04:3",
    formats=STANDARD_TABLE_FORMATS,
    read=_TABLE,
    obligations=_supplier(EachRow("理想", "零件号", SUPPLIER_STATUS, ExactlyOne("部件状态", NonEmptyExpect(blank_tokens=("N", "no", "否", "/", "-", "—", "NA", "n/a"))))),
)
def clause_3(carrier: CarrierWorkbook, rule: str, domain: DetailRows) -> DetailLayout:
    return _layout(carrier, rule, domain)


@clause(
    "L04:4",
    formats=STANDARD_TABLE_FORMATS,
    read=_TABLE,
    obligations=_supplier(EachRow("理想", "零件号", ("完成PPAP",), _APPROVED, when=RowCondition(("外协-国产", "外协-进口"), NonEmptyExpect())), continuations=True),
)
def clause_4(carrier: CarrierWorkbook, rule: str, domain: DetailRows) -> DetailLayout:
    return _layout(carrier, rule, domain)
