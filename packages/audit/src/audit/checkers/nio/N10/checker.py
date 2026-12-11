"""初始过程能力研究。"""

from decimal import Decimal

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
from audit.tools.layout_extractors import FieldBindSpec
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
    for chart in CAPACITY_CHARTS:
        sheets, scope = carrier.select_sheets(include=(chart,))
        if not sheets:
            evidence.missing(chart, f"缺少“{chart}”工作表", scope.searched_sources, labels=(chart,))
            continue
        searched = tuple(region(carrier, sheet, 1, 1, min(80, sheet.max_row), min(40, sheet.max_column)) for sheet in sheets)
        for sheet in sheets:
            short_term = "短期过程能力"
            facts, _ = carrier.bind_fields(sheet, {short_term: FieldBindSpec((short_term,), directions=())}, max_rows=80, max_cols=40)
            marker = facts[short_term]
            if isinstance(marker, Read):
                evidence.met(marker.source)
                break
        else:
            evidence.missing(f"{chart}的短期过程能力", "控制图中未找到“短期过程能力”字段", searched, labels=("短期过程能力",))

        for sheet in sheets:
            position = next(label_cells(sheet, lambda raw: compact(raw) == "cpk", max_rows=80, max_cols=40), None)
            if position is None:
                continue
            row, _, _, last_col = merge_bounds(sheet, *position)
            candidates = (read_cell(carrier, sheet, row, col, inherit_merge=True) for col in range(last_col + 1, min(last_col + 6, sheet.max_column) + 1))
            fact = next((value for value in candidates if isinstance(value, Unread) or not is_blank_token(value.raw, blank_tokens=WORKBOOK_BLANKS)), None)
            if fact is None:
                label = read_cell(carrier, sheet, *position)
                if isinstance(label, Read):
                    evidence.fail(f"{chart} Cpk", "短期过程能力Cpk应为大于1.33的数值", "Cpk字段右侧未填写数值", (label.source,))
            else:
                _cpk(evidence, f"{chart} Cpk", fact, allow_na=False)
            break
        else:
            evidence.missing(f"{chart}的Cpk", "控制图中未找到Cpk字段", searched, labels=("Cpk",))


@clause("N10:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, "N10:1", PpapDocumentType.INITIAL_PROCESS_CAPACITY_STUDY, lambda evidence: _stage(evidence, "P阶段Cpk结果"))


@clause("N10:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, "N10:2", PpapDocumentType.INITIAL_PROCESS_CAPACITY_STUDY, lambda evidence: _stage(evidence, "P阶段结果判定"))


@clause("N10:3", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, "N10:3", PpapDocumentType.INITIAL_PROCESS_CAPACITY_STUDY, _charts)
