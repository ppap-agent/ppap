"""测量系统分析评价。"""

from audit.checker_lib.nio.proof_shard_a import (
    MSA_PLAN_ALIASES,
    MSA_PLAN_SHEETS,
    MSA_RR_LABELS,
    MSA_RR_SHEETS,
    MSA_SUMMARY_SHEETS,
    MSA_TASK_FIELDS,
    WORKBOOK_BLANKS,
    ClauseEvidence,
    aliases_match,
    check_workbook,
    fact_sources,
    label_cells,
    merge_bounds,
    read_cell,
    read_table,
    region,
)
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.kinds import PpapDocumentType
from audit.proofs import ClauseProof, is_blank_token
from audit.tools.audit_ir import Read, Unread
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from documents.original import Original

_PLAN_REQUIRED = tuple(field for field in MSA_PLAN_ALIASES if field != "备注")
_RR_BLOCKS = ((8, 10), (13, 15), (18, 20))
_RR_MARKS = frozenset("√☑✔✓")


def _task_status(evidence: ClauseEvidence) -> None:
    carrier = evidence.carrier
    candidates, scope = carrier.select_sheets(include=MSA_SUMMARY_SHEETS)
    sheets = tuple(sheet for sheet in candidates if aliases_match(sheet.title, MSA_SUMMARY_SHEETS))
    summary = bool(sheets)
    if not summary:
        sheets, scope = carrier.select_sheets(include=MSA_PLAN_SHEETS)
    if not sheets:
        evidence.missing("任务项状态表", "未找到汇总页或测量系统分析计划表", scope.searched_sources, labels=(*MSA_SUMMARY_SHEETS, *MSA_PLAN_SHEETS))
        return
    searched = tuple(region(carrier, sheet, 1, 1, min(40, sheet.max_row), min(30, sheet.max_column)) for sheet in sheets)
    for field, aliases in MSA_TASK_FIELDS.items():
        keys = aliases if summary else aliases[:1]
        for sheet in sheets:
            label = next(label_cells(sheet, lambda raw: aliases_match(raw, keys), max_rows=40, max_cols=30), None)
            if label is None:
                continue
            first_row, first_col, last_row, last_col = merge_bounds(sheet, *label)
            if summary:
                end_row = last_row + int(first_row == last_row and first_col == last_col)
                values = (read_cell(carrier, sheet, row, last_col + 1, inherit_merge=True) for row in range(first_row, end_row + 1))
                decision = next(
                    (value for value in values if isinstance(value, Unread) or not is_blank_token(value.raw, blank_tokens=(*WORKBOOK_BLANKS, "是否完成"))),
                    read_cell(carrier, sheet, first_row, last_col + 1),
                )
            else:
                decision = read_cell(carrier, sheet, last_row + 1, last_col + 1, inherit_merge=True)
            evidence.allowed(field, decision, ("OK",), case_insensitive=False)
            break
        else:
            evidence.missing(field, f"未找到“{field}”字段", searched, labels=keys)


def _plan(evidence: ClauseEvidence) -> None:
    carrier = evidence.carrier
    sheets, scope = carrier.select_sheets(include=MSA_PLAN_SHEETS)
    tables = [read_table(carrier, sheet, MSA_PLAN_ALIASES, _PLAN_REQUIRED, max_header_row=80, exact=MSA_PLAN_ALIASES.keys()) for sheet in sheets]
    plans = [table for table in tables if table.present(_PLAN_REQUIRED)]
    if not plans:
        if tables:
            best = max(tables, key=lambda table: len(table.headers))
            evidence.table_ready(best, _PLAN_REQUIRED, MSA_PLAN_ALIASES)
        else:
            evidence.missing("测量系统分析计划表", "未找到测量系统分析计划表", scope.searched_sources, labels=MSA_PLAN_SHEETS)
        return
    seen = False
    unread = False
    for table in plans:
        evidence.table_ready(table, _PLAN_REQUIRED, MSA_PLAN_ALIASES)
        unread |= any(gap.scope_label == "明细表行数" for gap in table.scope.unread)
        for row in table.rows:
            serial = row.fields["序号"]
            if evidence.unread("序号", serial):
                unread = True
            if not isinstance(serial, Read) or is_blank_token(serial.raw, blank_tokens=WORKBOOK_BLANKS):
                continue
            seen = True
            for field in _PLAN_REQUIRED[1:]:
                evidence.require(field, row.fields[field], WORKBOOK_BLANKS)
    if not seen and not unread:
        evidence.missing("计划表数据行", "所有测量系统分析计划表都没有序号有内容的数据行", tuple(source for table in plans for source in table.scope.searched_sources), labels=("序号",))


def _rr_samples(evidence: ClauseEvidence) -> None:
    carrier = evidence.carrier
    sheets, scope = carrier.select_sheets(include=MSA_RR_SHEETS, exclude=("填表指南",))
    if not sheets:
        evidence.missing("量具重复性和再现性数据表", "未找到R&R数据表", scope.searched_sources, labels=MSA_RR_SHEETS)
        return
    shortfalls = []
    uncertain: list[Unread] = []
    for sheet in sheets:
        groups = [[read_cell(carrier, sheet, row, col) for row in range(start, end + 1) for col in range(3, 13)] for start, end in _RR_BLOCKS]
        reads = [[fact for fact in group if isinstance(fact, Read) and not is_blank_token(fact.raw, blank_tokens=WORKBOOK_BLANKS)] for group in groups]
        counts = [len(group) for group in reads]
        if all(count >= 10 for count in counts) and sum(counts) == 90:
            evidence.met(*(fact.source for group in reads for fact in group), summary="A、B、C三位测量人的90格数据已填写。")
            return

        blank = [fact for group in groups for fact in group if isinstance(fact, Read) and is_blank_token(fact.raw, blank_tokens=WORKBOOK_BLANKS)]
        if blank:
            regions = tuple(region(carrier, sheet, start, 3, end, 12) for start, end in _RR_BLOCKS)
            shortfalls.append((sheet.title, counts, regions))
        else:
            uncertain.extend(fact for group in groups for fact in group if isinstance(fact, Unread))

    if uncertain:
        evidence.gap("R&R样本区", "有一张R&R表的样本区存在未读项目，无法确认是否有一张完整的表", fact_sources(*uncertain))
        return
    observations = [f"{title}中A、B、C分别读到{a}、{b}、{c}格" for title, (a, b, c), _ in shortfalls]
    sources = tuple(source for _, _, regions in shortfalls for source in regions)
    evidence.fail("R&R样本区", "至少一张R&R表中A、B、C的90格样本数据应全部填写", "；".join(observations), sources)


def _rr_conclusion(evidence: ClauseEvidence) -> None:
    carrier = evidence.carrier
    sheets, scope = carrier.select_sheets(include=MSA_RR_SHEETS, exclude=("填表指南",))
    if not sheets:
        evidence.missing("量具重复性和再现性数据表", "未找到R&R数据表", scope.searched_sources, labels=MSA_RR_SHEETS)
        return
    searched = tuple(region(carrier, sheet, 1, 1, min(160, sheet.max_row), min(24, sheet.max_column)) for sheet in sheets)
    for sheet in sheets:
        position = next(label_cells(sheet, lambda raw: aliases_match(raw, MSA_RR_LABELS), max_rows=160, max_cols=24), None)
        if position is None:
            continue
        row, col = position
        label = read_cell(carrier, sheet, row, col)
        choice = read_cell(carrier, sheet, row, col - 1, inherit_merge=True) if col > 1 else None
        if isinstance(choice, Unread):
            evidence.unread("R&R可接受结论", choice)
            return
        chars = _RR_MARKS.intersection(str(choice.raw)) if isinstance(choice, Read) else set()
        if chars and isinstance(choice, Read) and isinstance(label, Read):
            option = "该量具可接受"
            glyph = min(chars)
            states, _ = carrier.observe_checkbox((option,), cell_texts=((glyph, choice.source), (option, label.source)))
            mark = states[option]
            if isinstance(mark, Read) and mark.raw:
                evidence.met(*fact_sources(choice, label))
                return
        sources = fact_sources(label, choice) if choice is not None else fact_sources(label)
        evidence.fail("R&R可接受结论", "在“R&R<10%:该量具可接受”紧左侧勾选√、☑、✔或✓", "“该量具可接受”没有规定的勾选标记", sources)
        return
    evidence.missing("R&R可接受结论", "未找到“R&R<10%:该量具可接受”选项", searched, labels=MSA_RR_LABELS)


@clause("N09:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, "N09:1", PpapDocumentType.MSA_REPORT, _task_status)


@clause("N09:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, "N09:2", PpapDocumentType.MSA_REPORT, _plan)


@clause("N09:3", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, "N09:3", PpapDocumentType.MSA_REPORT, _rr_samples)


@clause("N09:4", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, "N09:4", PpapDocumentType.MSA_REPORT, _rr_conclusion)
