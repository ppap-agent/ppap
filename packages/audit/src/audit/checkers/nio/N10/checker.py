"""初始过程能力研究。"""

from dataclasses import replace
from decimal import Decimal
from functools import partial

from audit.checker_lib.capacity import CCSC
from audit.checker_lib.excel import merge_bounds, read_cell
from audit.checker_lib.nio.proof_shard_a import (
    CAPACITY_CHARTS,
    ClauseEvidence,
    region,
    text,
)
from audit.clauses import clause
from audit.kinds import PpapDocumentType
from audit.proofs import BoundsCriterion, EachCriterion, InSetExpect, KeyedColumn, is_blank_token
from audit.tools.audit_ir import Unread
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, ColumnLayout, SelectedFields, open_carrier_workbook

_CPK = BoundsCriterion(unit="无量纲", lower=Decimal("1.33"), lower_inclusive=False, require_number=True)
_STAGE_CPK = _CPK.model_copy(update={"allowed_tokens": ("NA",)})
_STAGE_DECISION = InSetExpect(allowed=("达标",))


_TABLE = partial(open_carrier_workbook, doc_type=PpapDocumentType.INITIAL_PROCESS_CAPACITY_STUDY)


@clause("N10:1", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=KeyedColumn("蔚来", "工序流程编号", "P阶段Cpk结果", _STAGE_CPK, "first_blank"))
def clause_1() -> ColumnLayout:
    return replace(CCSC, header_limit=80)


@clause("N10:2", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=KeyedColumn("蔚来", "工序流程编号", "P阶段结果判定", _STAGE_DECISION, "first_blank"))
def clause_2() -> ColumnLayout:
    return replace(CCSC, header_limit=80)


@clause("N10:3", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachCriterion("蔚来", CAPACITY_CHARTS, _CPK, "Cpk"))
def clause_3(carrier: CarrierWorkbook, rule: str, chart: str) -> SelectedFields:
    evidence = ClauseEvidence(carrier, rule)
    scan_rows, scan_cols = 80, 40
    sheets, scope = carrier.select_sheets(include=(chart,))
    if not sheets:
        evidence.missing(chart, f"缺少“{chart}”工作表", scope.searched_sources, labels=(chart,))
        return SelectedFields((), tuple(evidence.outcomes))
    searched = tuple(region(carrier, sheet, 1, 1, min(scan_rows, sheet.max_row or 1), min(scan_cols, sheet.max_column or 1)) for sheet in sheets)
    marker = None
    operand = None
    for sheet in sheets:
        labels = [
            ((cell.row, cell.column), label)
            for row in sheet.iter_rows(max_row=min(sheet.max_row, scan_rows), max_col=min(sheet.max_column, scan_cols))
            for cell in row
            if (label := text(cell.value).casefold()) in {"短期过程能力", "长期过程能力", "cpk"}
        ]
        # A separate chart sheet may supply Cpk. A chart with named sections must supply the short-term Cpk.
        short_term = all(label == "cpk" for _, label in labels)
        for cell, label in labels:
            if label == "cpk":
                if short_term and operand is None:
                    operand = sheet, cell
            else:
                short_term = label == "短期过程能力"
                if short_term and marker is None:
                    marker = read_cell(carrier, sheet, *cell)
    if marker is None:
        evidence.missing(f"{chart}的短期过程能力", "前80行、前40列内未找到短期过程能力字段", searched, labels=("短期过程能力",))
        return SelectedFields((), tuple(evidence.outcomes))
    if isinstance(marker, Unread):
        evidence.unread(f"{chart}的短期过程能力", marker)
        return SelectedFields((), tuple(evidence.outcomes))
    evidence.met(marker.source)
    if operand is None:
        evidence.missing(f"{chart}的Cpk", "前80行、前40列内未找到短期过程能力的Cpk字段", searched, labels=("Cpk",))
        return SelectedFields((), tuple(evidence.outcomes))
    block_sheet, cpk_pos = operand
    cpk_label = read_cell(carrier, block_sheet, *cpk_pos)
    if isinstance(cpk_label, Unread):
        evidence.unread(f"{chart}的Cpk", cpk_label)
        return SelectedFields((), tuple(evidence.outcomes))
    evidence.met(cpk_label.source)
    row, _, _, last_col = merge_bounds(block_sheet, *cpk_pos)
    candidates = (read_cell(carrier, block_sheet, row, col, inherit_merge=True) for col in range(last_col + 1, min(last_col + 6, block_sheet.max_column) + 1))
    fact = next((value for value in candidates if isinstance(value, Unread) or not is_blank_token(value.raw)), None)
    if fact is None:
        evidence.fail(f"{chart} Cpk", "短期过程能力Cpk应为大于1.33的数值", "Cpk字段右侧未填写数值", (cpk_label.source,))
        return SelectedFields((), tuple(evidence.outcomes))
    return SelectedFields(((f"{chart}/Cpk", carrier.translate_fact(fact)),), tuple(evidence.outcomes))
