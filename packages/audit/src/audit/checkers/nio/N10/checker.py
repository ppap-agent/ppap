"""初始过程能力研究。"""

from decimal import Decimal

from audit.checker_lib.excel import merge_bounds, read_cell
from audit.checker_lib.nio.proof_shard_a import (
    CAPACITY_ALIASES,
    CAPACITY_CHARTS,
    CAPACITY_SHEET,
    ClauseEvidence,
    Fact,
    check_workbook,
    read_table,
    region,
    same_row_header,
    text,
)
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.kinds import PpapDocumentType
from audit.proofs import BoundsCriterion, ClauseProof, ColumnCriterion, InSetExpect, is_blank_token
from audit.tools.audit_ir import Unread, check_scalar
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, SelectedColumn, open_carrier_workbook
from documents.original import Original

_CPK = BoundsCriterion(unit="无量纲", lower=Decimal("1.33"), lower_inclusive=False, require_number=True)
_STAGE_CPK = _CPK.model_copy(update={"allowed_tokens": ("NA",)})
_STAGE_DECISION = InSetExpect(allowed=("达标",))


def _cpk(evidence: ClauseEvidence, field: str, fact: Fact, *, point_id: str, criterion: BoundsCriterion) -> None:
    proof = check_scalar(evidence.carrier.translate_fact(fact), criterion, point_id=point_id, field=field, rule_quote=evidence.rule_text)
    evidence.outcomes.extend(proof.outcomes)
    evidence.target_checks.extend(proof.target_checks)


def _select(evidence: ClauseEvidence, field: str) -> SelectedColumn | None:
    carrier = evidence.carrier
    sheets, scope = carrier.select_sheets(include=CAPACITY_SHEET, exclude=("模板",), max_anchor_rows=80, max_anchor_cols=80)
    if not sheets:
        eligible, _ = carrier.select_sheets(exclude=("模板",), fallback_all=True)
        sheets = same_row_header(eligible, CAPACITY_ALIASES, min_hits=1, max_rows=80, max_cols=80)
    if not sheets:
        evidence.missing("产品过程CCSC特性管理清单", "未找到CCSC清单表", scope.searched_sources, labels=(*CAPACITY_SHEET, "工序流程编号"))
        return None
    if len(sheets) != 1:
        evidence.fail("CCSC清单主表", "应只有一张产品过程CCSC特性管理清单", "有多张工作表符合CCSC清单结构", scope.searched_sources)
        return None

    required = ("工序流程编号", field)
    table = read_table(carrier, sheets[0], CAPACITY_ALIASES, required, max_header_row=80, exact=required, header_only=True)
    if not evidence.table_ready(table, required, CAPACITY_ALIASES):
        return None
    selection = carrier.select_column_rows(
        table.sheet,
        first_row=table.data_start,
        key_col=table.column("工序流程编号"),
        value_col=table.column(field),
        field=field,
        stop_at_empty_key=True,
    )
    if not selection.entries and not selection.gaps:
        evidence.missing("工序流程编号数据行", "CCSC数据区没有有效的工序流程编号数据行", table.scope.searched_sources, labels=CAPACITY_ALIASES["工序流程编号"])
    return selection


def _sites(doc: Original, field: str, rule: str):
    with open_carrier_workbook(doc) as carrier:
        if carrier.issue:
            return None
        selection = _select(ClauseEvidence(carrier, rule), field)
        return selection.sites() if selection and not selection.gaps else None


def _stage(evidence: ClauseEvidence, field: str) -> None:
    selection = _select(evidence, field)
    if selection is not None:
        proof = selection.evaluate(_STAGE_CPK if field == "P阶段Cpk结果" else _STAGE_DECISION, evidence.rule_text)
        if proof is not None:
            evidence.outcomes.extend(proof.outcomes)
            evidence.target_checks.extend(proof.target_checks)


def _charts(evidence: ClauseEvidence) -> None:
    carrier = evidence.carrier
    scan_rows, scan_cols = 80, 40
    for chart in CAPACITY_CHARTS:
        sheets, scope = carrier.select_sheets(include=(chart,))
        if not sheets:
            evidence.missing(chart, f"缺少“{chart}”工作表", scope.searched_sources, labels=(chart,))
            continue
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
            continue
        if isinstance(marker, Unread):
            evidence.unread(f"{chart}的短期过程能力", marker)
            continue
        evidence.met(marker.source)
        if operand is None:
            evidence.missing(f"{chart}的Cpk", "前80行、前40列内未找到短期过程能力的Cpk字段", searched, labels=("Cpk",))
            continue
        block_sheet, cpk_pos = operand
        cpk_label = read_cell(carrier, block_sheet, *cpk_pos)
        if isinstance(cpk_label, Unread):
            evidence.unread(f"{chart}的Cpk", cpk_label)
            continue
        evidence.met(cpk_label.source)
        row, _, _, last_col = merge_bounds(block_sheet, *cpk_pos)
        candidates = (read_cell(carrier, block_sheet, row, col, inherit_merge=True) for col in range(last_col + 1, min(last_col + 6, block_sheet.max_column) + 1))
        fact = next((value for value in candidates if isinstance(value, Unread) or not is_blank_token(value.raw)), None)
        if fact is None:
            evidence.fail(f"{chart} Cpk", "短期过程能力Cpk应为大于1.33的数值", "Cpk字段右侧未填写数值", (cpk_label.source,))
        else:
            _cpk(evidence, f"{chart} Cpk", fact, point_id=f"{chart}/Cpk", criterion=_CPK)


@clause("N10:1", formats=STANDARD_TABLE_FORMATS, field_criteria={"P阶段Cpk结果": ColumnCriterion(_STAGE_CPK, _sites)})
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, "N10:1", PpapDocumentType.INITIAL_PROCESS_CAPACITY_STUDY, lambda evidence: _stage(evidence, "P阶段Cpk结果"))


@clause("N10:2", formats=STANDARD_TABLE_FORMATS, field_criteria={"P阶段结果判定": ColumnCriterion(_STAGE_DECISION, _sites)})
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, "N10:2", PpapDocumentType.INITIAL_PROCESS_CAPACITY_STUDY, lambda evidence: _stage(evidence, "P阶段结果判定"))


@clause("N10:3", formats=STANDARD_TABLE_FORMATS, field_criteria={f"{chart} Cpk": _CPK for chart in CAPACITY_CHARTS})
def clause_3(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, "N10:3", PpapDocumentType.INITIAL_PROCESS_CAPACITY_STUDY, _charts)
