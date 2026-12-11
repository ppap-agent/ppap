"""Li Auto supplier list."""

from audit.checker_lib.li.proof_shard_a import (
    MATERIAL_FIELDS,
    SUPPLIER,
    SUPPLIER_MATERIAL_BLANKS,
    SUPPLIER_PART_BLANKS,
    SUPPLIER_STATUS,
    SUPPLIER_STOPS,
    TEXT_BLANKS,
    Findings,
    Table,
    compact,
    has_four_decimals,
    open_report,
    present,
    rule_text,
    table_grids,
)
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.kinds import PpapDocumentType
from audit.proofs import ClauseProof, ConditionalCriterion, InSetExpect
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, issue_proof
from documents.original import Original

_DOC_TYPE = PpapDocumentType.SUB_SUPPLIER_LIST
_PART = "零件号"
_WEIGHT = "单件重量"
_PPAP = "完成PPAP"
_APPROVED = InSetExpect(allowed=("Y",), case_insensitive=True)
_UNSELECTED = {"", "n", "no", "否", "/", "-", "—", "na", "n/a"}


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
        candidates, scope = table_grids(carrier, SUPPLIER)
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
    for row in table.rows(_PART, stops=SUPPLIER_STOPS, expand_anchor=number == 4):
        part = table.cell(row, _PART)
        part_read = findings.read(_PART, part)
        if part_read is None:
            part_unread = True
            continue
        part_key = compact(part_read.raw).lower()
        if any(label in part_key for label in ("零件号", "partno", "componentnumber")) or part_key in {compact(alias).lower() for alias in SUPPLIER.aliases[_PART]}:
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
