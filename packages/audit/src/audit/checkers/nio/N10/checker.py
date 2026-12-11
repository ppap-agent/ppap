"""初始过程能力研究。"""

from decimal import Decimal
from typing import Any

from audit.checker_lib.nio.proof_shard_a import (
    CAPACITY_ALIASES,
    CAPACITY_CHARTS,
    CAPACITY_SHEET,
    WORKBOOK_BLANKS,
    ClauseEvidence,
    Fact,
    check_workbook,
    decimal_number,
    label_cells,
    merge_bounds,
    read_cell,
    read_table,
    region,
    same_row_header,
    text,
)
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.kinds import PpapDocumentType
from audit.proofs import ClauseProof, is_blank_token
from audit.tools.audit_ir import Read, Unread
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from audit.tools.compare import compact
from documents.original import Original

_MIN_CPK = Decimal("1.33")


def _cpk(evidence: ClauseEvidence, field: str, fact: Fact, *, allow_na: bool) -> None:
    if not isinstance(fact, Read):
        evidence.unread(field, fact)
        return
    value = text(fact.raw)
    if allow_na and value.casefold() == "na":
        evidence.met(fact.source)
        return
    number = decimal_number(value)
    if number is None:
        requirement = "Cpk应为NA或大于1.33的数值" if allow_na else "Cpk应为大于1.33的数值"
        evidence.fail(field, requirement, f"“{field}”未填写有效Cpk数值", (fact.source,))
    else:
        evidence.bounds(field, fact, number, _MIN_CPK, None, lower_inclusive=False)


def _stage(evidence: ClauseEvidence, field: str) -> None:
    carrier = evidence.carrier
    sheets, scope = carrier.select_sheets(include=CAPACITY_SHEET, exclude=("模板",), max_anchor_rows=80, max_anchor_cols=80)
    if not sheets:
        eligible, _ = carrier.select_sheets(exclude=("模板",), fallback_all=True)
        sheets = same_row_header(eligible, CAPACITY_ALIASES, min_hits=1, max_rows=80, max_cols=80)
    if not sheets:
        evidence.missing("产品过程CCSC特性管理清单", "未找到CCSC清单表", scope.searched_sources, labels=(*CAPACITY_SHEET, "工序流程编号"))
        return
    if len(sheets) != 1:
        evidence.fail("CCSC清单主表", "应只有一张产品过程CCSC特性管理清单", "有多张工作表符合CCSC清单结构", scope.searched_sources)
        return

    required = ("工序流程编号", field)
    table = read_table(carrier, sheets[0], CAPACITY_ALIASES, required, max_header_row=80, inherit=("工序流程编号",))
    if not evidence.table_ready(table, required, CAPACITY_ALIASES):
        return
    next_row = table.data_start
    for row in table.rows:
        process = row.fields["工序流程编号"]
        if row.row_index != next_row or isinstance(process, Read) and is_blank_token(process.raw, blank_tokens=WORKBOOK_BLANKS):
            break
        if evidence.unread("工序流程编号", process):
            return
        next_row += 1
        if field == "P阶段Cpk结果":
            _cpk(evidence, field, row.fields[field], allow_na=True)
        else:
            evidence.allowed(field, row.fields[field], ("达标",), case_insensitive=False)
    if next_row == table.data_start:
        evidence.missing("工序流程编号数据行", "CCSC数据区没有有效的工序流程编号数据行", table.scope.searched_sources, labels=CAPACITY_ALIASES["工序流程编号"])


def _charts(evidence: ClauseEvidence) -> None:
    carrier = evidence.carrier
    scan_rows, scan_cols = 200, 60
    for chart in CAPACITY_CHARTS:
        sheets, scope = carrier.select_sheets(include=(chart,))
        if not sheets:
            evidence.missing(chart, f"缺少“{chart}”工作表", scope.searched_sources, labels=(chart,))
            continue
        searched = tuple(region(carrier, sheet, 1, 1, min(scan_rows, max(1, sheet.max_row or 1)), min(scan_cols, max(1, sheet.max_column or 1))) for sheet in sheets)
        truncated = any((sheet.max_row or 0) > scan_rows or (sheet.max_column or 0) > scan_cols for sheet in sheets)

        matched_block: tuple[Any, int, int, Any] | None = None
        for sheet in sheets:
            marker_pos = next(label_cells(sheet, lambda raw: "短期过程能力" in compact(raw), max_rows=scan_rows, max_cols=scan_cols), None)
            if marker_pos is None:
                continue
            marker_fact = read_cell(carrier, sheet, *marker_pos)
            if isinstance(marker_fact, Unread):
                evidence.unread(f"{chart}的短期过程能力", marker_fact)
                matched_block = (sheet, marker_pos[0], marker_pos[1], marker_fact)
                break
            evidence.met(marker_fact.source)
            matched_block = (sheet, marker_pos[0], marker_pos[1], marker_fact)
            break
        if matched_block is None:
            if truncated:
                evidence.gap(f"{chart}的短期过程能力", f"工作表超出扫描范围（{scan_rows}行×{scan_cols}列），尚未确认“短期过程能力”及Cpk", searched)
            else:
                evidence.missing(f"{chart}的短期过程能力", "控制图中未找到“短期过程能力”字段", searched, labels=("短期过程能力",))
            continue

        block_sheet, m_row, m_col, marker_fact = matched_block
        if isinstance(marker_fact, Unread):
            continue
        col_min = max(1, m_col - 4)
        col_max = min(block_sheet.max_column or 1, scan_cols, m_col + 15)
        row_max = min(block_sheet.max_row or 1, scan_rows, m_row + 20)
        cpk_pos: tuple[int, int] | None = None
        for r in range(m_row, row_max + 1):
            if r > m_row and any("长期过程能力" in compact(block_sheet.cell(r, c).value) for c in range(col_min, col_max + 1)):
                break
            for c in range(col_min, col_max + 1):
                if compact(block_sheet.cell(r, c).value) == "cpk":
                    cpk_pos = (r, c)
                    break
            if cpk_pos is not None:
                break

        if cpk_pos is None:
            if (block_sheet.max_row or 0) > scan_rows and m_row + 20 > scan_rows or (block_sheet.max_column or 0) > scan_cols and m_col + 15 > scan_cols:
                evidence.gap(f"{chart}的Cpk", "短期过程能力区域靠近扫描边界，尚未完整核实Cpk字段", (marker_fact.source,))
            else:
                evidence.missing(f"{chart}的Cpk", "短期过程能力区域未找到Cpk字段", (marker_fact.source,), labels=("Cpk",))
            continue

        row, _, _, last_col = merge_bounds(block_sheet, *cpk_pos)
        candidates = (read_cell(carrier, block_sheet, row, col, inherit_merge=True) for col in range(last_col + 1, min(last_col + 6, block_sheet.max_column) + 1))
        fact = next((value for value in candidates if isinstance(value, Unread) or not is_blank_token(value.raw, blank_tokens=WORKBOOK_BLANKS)), None)
        if fact is None:
            label = read_cell(carrier, block_sheet, *cpk_pos)
            if isinstance(label, Read):
                evidence.fail(f"{chart} Cpk", "短期过程能力Cpk应为大于1.33的数值", "Cpk字段右侧未填写数值", (label.source,))
            else:
                evidence.unread(f"{chart} Cpk", label)
        else:
            _cpk(evidence, f"{chart} Cpk", fact, allow_na=False)


@clause("N10:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, "N10:1", PpapDocumentType.INITIAL_PROCESS_CAPACITY_STUDY, lambda evidence: _stage(evidence, "P阶段Cpk结果"))


@clause("N10:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, "N10:2", PpapDocumentType.INITIAL_PROCESS_CAPACITY_STUDY, lambda evidence: _stage(evidence, "P阶段结果判定"))


@clause("N10:3", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, "N10:3", PpapDocumentType.INITIAL_PROCESS_CAPACITY_STUDY, _charts)
