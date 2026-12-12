"""Li Auto supplier list."""

from functools import partial

from audit.checker_lib.li.proof_shard_a import (
    MATERIAL_FIELDS,
    SUPPLIER,
    SUPPLIER_SIGNATURE_LABELS,
    SUPPLIER_STATUS,
    TEXT_BLANKS,
    Findings,
    Grid,
    compact,
    header_search,
    present,
)
from audit.clauses import clause
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell
from audit.proofs import DecimalPlaces, EachRow, ExactlyOne, InSetExpect, NonEmptyExpect, ReadScope, RowCondition
from audit.tools.audit_ir import Read, Unread
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedRows, met_outcome, open_carrier_workbook
from audit.tools.layout_extractors import DetailRow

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


def _supplier_rows(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...], *, continuations: bool = False) -> SelectedRows:
    findings = Findings(carrier, rule)
    grids, scope = _main_grids(carrier)
    if not grids:
        findings.missing("主表", "未找到材料产品及分供清单主表", scope.searched_sources, SUPPLIER.titles)
    rows: list[tuple[str, DetailRow]] = []
    for grid in grids:
        table = findings.require_table(grid, SUPPLIER, columns)
        if table is None:
            continue
        start = len(rows)
        first_part = None
        data = False
        header = grid.ops.get_effective_cell_value(grid.sheet, *table.columns[_PART])
        headers = {role: grid.cell(*table.columns[role]) for role in columns}
        for role, label in headers.items():
            if carrier.source_format == "pdf" and isinstance(label, Read) and isinstance(label.source.locator, ExcelCell):
                printed = carrier.printed_cell(label.source.locator)
                if printed and any(compact(alias).casefold() in compact(printed.excerpt).casefold() for alias in SUPPLIER.aliases[role]):
                    headers[role] = Read(printed.excerpt, printed)
        labels = {compact(label).lower() for label in (header, *SUPPLIER.aliases[_PART], "Part No.", "Component Number")}
        for row in table.rows(_PART, expand_anchor=True):
            first = next((value.strip().lower() for value in grid.ops.iter_effective_row_values(grid.sheet, row) if value.strip()), "")
            if any(label in first for label in SUPPLIER_SIGNATURE_LABELS):
                break
            if first.startswith(("注：", "note:")):
                if continuations:
                    break
                continue
            part = table.cell(row, _PART)
            if isinstance(part, Read) and compact(part.raw).lower() in labels:
                continue
            if continuations and "序号" in table.columns:
                data |= present(table.cell(row, "序号"), TEXT_BLANKS)
            if isinstance(part, Read):
                if present(part, ("", "/", "-", "na")):
                    if first_part is None:
                        first_part = part
                elif not (first_part and continuations):
                    continue
                elif not first and not any(isinstance(table.cell(row, role), Unread) for role in columns):
                    continue
            # L04:4 uses the first populated part as the start of the scope, including continuation rows.
            if continuations and first_part is not None:
                part = first_part
            data = True
            fields = {}
            for role in columns:
                value = part if role == _PART else table.cell(row, role)
                label = headers[role]
                if isinstance(value, Read) and isinstance(label, Read):
                    value = Read(value.raw, value.source, label.source)
                fields[role] = carrier.translate_fact(value)
            rows.append((f"{grid.sheet.title}!R{row}", DetailRow(row, fields, {})))
        if not data:
            findings.defect(_PART, "主数据区应至少有一条有效记录", "未识别到有效零件号数据行", grid.region(table.header))
        elif len(rows) == start:
            findings.outcomes.append(met_outcome(carrier, grid.region(table.header)))
    return SelectedRows(tuple(rows), tuple(findings.outcomes))


@clause("L04:1", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("理想", "零件号", ("单件重量",), DecimalPlaces(4, "numeric_cell")))
def clause_1(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _supplier_rows(carrier, rule, columns)


@clause("L04:2", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("理想", "零件号", MATERIAL_FIELDS, NonEmptyExpect(blank_tokens=("-", "—"))))
def clause_2(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _supplier_rows(carrier, rule, columns)


@clause(
    "L04:3",
    formats=STANDARD_TABLE_FORMATS,
    read=_TABLE,
    obligations=EachRow("理想", "零件号", SUPPLIER_STATUS, ExactlyOne("部件状态", NonEmptyExpect(blank_tokens=("N", "no", "否", "/", "-", "—", "NA", "n/a")))),
)
def clause_3(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _supplier_rows(carrier, rule, columns)


@clause("L04:4", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("理想", "零件号", ("完成PPAP",), _APPROVED, when=RowCondition(("外协-国产", "外协-进口"), NonEmptyExpect())))
def clause_4(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _supplier_rows(carrier, rule, columns, continuations=True)
