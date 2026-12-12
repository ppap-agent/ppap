"""Li Auto supplier list."""

from audit.checker_lib.li.proof_shard_a import (
    MATERIAL_FIELDS,
    SUPPLIER,
    SUPPLIER_MATERIAL_BLANKS,
    SUPPLIER_PART_BLANKS,
    SUPPLIER_SIGNATURE_LABELS,
    SUPPLIER_STATUS,
    TEXT_BLANKS,
    Findings,
    Grid,
    Table,
    compact,
    has_four_decimals,
    header_search,
    open_report,
    present,
    rule_text,
)
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.kinds import PpapDocumentType
from audit.proofs import ClauseProof, ConditionalCriterion, InSetExpect, ReadScope
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, issue_proof
from documents.original import Original

_DOC_TYPE = PpapDocumentType.SUB_SUPPLIER_LIST
_PART = "零件号"
_WEIGHT = "单件重量"
_PPAP = "完成PPAP"
_APPROVED = InSetExpect(allowed=("Y",), case_insensitive=True)
_UNSELECTED = {"", "n", "no", "否", "/", "-", "—", "na", "n/a"}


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


def _check_list(doc: Original, batch: GroupContextInput, number: int) -> ClauseProof | PreparedProof:
    rule = rule_text(doc, batch, f"L04:{number}")
    required = {
        1: (_WEIGHT, _PART),
        2: (_PART, *MATERIAL_FIELDS),
        3: (*SUPPLIER_STATUS, _PART),
        4: (_PART, "外协-国产", "外协-进口", _PPAP),
    }[number]
    with open_report(doc, doc_type=_DOC_TYPE) as carrier:
        if carrier.issue:
            return issue_proof(carrier, rule_text=rule, requirement="材料产品及分供清单应有可读的主表")
        findings = Findings(carrier, rule)
        candidates, scope = _main_grids(carrier)
        findings.add_scope(scope)
        if not candidates:
            findings.missing("主表", "未找到材料产品及分供清单主表", scope.searched_sources, SUPPLIER.titles)
        for grid in candidates:
            table = findings.require_table(grid, SUPPLIER, required)
            if table is not None:
                _check_rows(findings, table, number)
        return findings.finish()


def _check_rows(findings: Findings, table: Table, number: int) -> None:
    active_part = False
    part_unread = False
    has_table_data = False
    header = table.grid.ops.get_effective_cell_value(table.grid.sheet, *table.columns[_PART])
    part_headers = {compact(label).lower() for label in (header, *SUPPLIER.aliases[_PART], "Part No.", "Component Number")}
    for row in table.rows(_PART, expand_anchor=number == 4):
        first = next((value.strip().lower() for value in table.grid.ops.iter_effective_row_values(table.grid.sheet, row) if value.strip()), "")
        if first.startswith(("注：", "note:")) or any(label in first for label in SUPPLIER_SIGNATURE_LABELS):
            break
        part = table.cell(row, _PART)
        part_read = findings.read(_PART, part)
        if part_read is None:
            part_unread = True
            continue
        part_key = compact(part_read.raw).lower()
        if part_key in part_headers:
            continue
        has_part = present(part_read, SUPPLIER_PART_BLANKS)
        active_part = active_part or has_part
        has_table_data = has_table_data or has_part
        if number == 4:
            if "序号" in table.columns:
                has_table_data |= present(table.cell(row, "序号"), TEXT_BLANKS)
            if active_part:
                _check_approval(findings, table, row)
        elif has_part:
            _check_part(findings, table, row, number)
    if not part_unread and (not active_part if number != 4 else not has_table_data):
        findings.defect(_PART, "主数据区应至少有一条有效记录", "未识别到有效零件号数据行", table.grid.region(table.header))


def _check_part(findings: Findings, table: Table, row: int, number: int) -> None:
    if number == 1:
        fact = findings.read(_WEIGHT, table.cell(row, _WEIGHT))
        if fact is not None:
            grid = table.grid
            col = table.columns[_WEIGHT][1]
            merge = grid.ops.get_detailed_merge_info(grid.sheet, row, col)
            cell = grid.sheet.cell(merge.min_row, merge.min_col) if merge else grid.sheet.cell(row, col)
            if not has_four_decimals(fact.raw, cell.number_format):
                findings.defect(_WEIGHT, "单件重量必须是四位小数格式", f"单件重量为“{fact.raw}”", fact.source)
    elif number == 2:
        for role in MATERIAL_FIELDS:
            findings.nonempty(role, table.cell(row, role), SUPPLIER_MATERIAL_BLANKS)
    else:
        statuses = [findings.read(role, table.cell(row, role)) for role in SUPPLIER_STATUS]
        selected = sum(compact(fact.raw).lower() not in _UNSELECTED for fact in statuses if fact is not None)
        if selected > 1 or (selected == 0 and all(fact is not None for fact in statuses)):
            findings.defect("部件状态", "部件状态列必须且仅能勾选一列", f"部件状态勾选了 {selected} 列", *(fact.source for fact in statuses if fact is not None))


def _check_approval(findings: Findings, table: Table, row: int) -> None:
    statuses = tuple(table.cell(row, role) for role in ("外协-国产", "外协-进口"))
    if any(present(fact, TEXT_BLANKS) for fact in statuses):
        findings.require_set(_PPAP, table.cell(row, _PPAP), _APPROVED)
    else:
        for role, fact in zip(("外协-国产", "外协-进口"), statuses, strict=True):
            findings.read(role, fact)


@clause("L04:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check_list(doc, batch, 1)


@clause("L04:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check_list(doc, batch, 2)


@clause("L04:3", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check_list(doc, batch, 3)


@clause("L04:4", formats=STANDARD_TABLE_FORMATS, field_criteria={_PPAP: ConditionalCriterion(_APPROVED)})
def clause_4(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _check_list(doc, batch, 4)
