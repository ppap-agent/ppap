"""材料、产品及分供方清单。"""

from collections.abc import Callable

from audit.checker_lib.excel import merge_bounds
from audit.checker_lib.nio.proof_shard_a import (
    SUPPLIER_ALIASES,
    SUPPLIER_EXCLUDE,
    SUPPLIER_MATERIAL_FIELDS,
    SUPPLIER_SHEETS,
    SUPPLIER_STATUS_FIELDS,
    ClauseEvidence,
    ScannedTable,
    check_workbook,
    fact_sources,
    read_table,
    same_row_header,
    text,
    weight_decimal_places,
)
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.kinds import PpapDocumentType
from audit.proofs import ClauseProof, ConditionalCriterion, InSetExpect, is_blank_token
from audit.tools.audit_ir import Read, Unread
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from audit.tools.layout_extractors import DetailRow
from documents.original import Original

_APPROVED = InSetExpect(allowed=("Y",), case_insensitive=True)
_UNSELECTED = frozenset({"", "n", "否", "/", "-", "na"})


def _footer_value(table: ScannedTable, row: int, value: object) -> bool:
    """A signature label or note merged across the part column is outside the records."""
    raw = text(value).casefold()
    if not (raw.startswith(("注：", "注:", "note:")) or "签字" in raw or "signature" in raw):
        return False
    _, left, _, right = merge_bounds(table.sheet, row, table.column("零件号"))
    return left < right


def _supplier_rows(
    evidence: ClauseEvidence,
    fields: tuple[str, ...],
    check: Callable[[ClauseEvidence, ScannedTable, DetailRow], None],
) -> None:
    carrier = evidence.carrier
    sheets, scope = carrier.select_sheets(include=SUPPLIER_SHEETS, exclude=SUPPLIER_EXCLUDE, max_anchor_rows=20, max_anchor_cols=80)
    if not sheets:
        eligible, _ = carrier.select_sheets(exclude=SUPPLIER_EXCLUDE, fallback_all=True)
        sheets = same_row_header(eligible, SUPPLIER_ALIASES, min_hits=2, max_rows=20, max_cols=80)
    if not sheets:
        evidence.missing("材料、产品及分供方清单", "未找到有清单表头的工作表", scope.searched_sources, labels=(*SUPPLIER_SHEETS, "零件号"))
    required = ("零件号", *fields)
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
                check(evidence, table, row)
        truncated = any(gap.scope_label == "明细表行数" for gap in table.scope.unread)
        if not seen_part and not unknown_part and not truncated:
            evidence.missing("零件号数据行", "清单中没有有效零件号的行", table.scope.searched_sources, labels=SUPPLIER_ALIASES["零件号"])


def _weight(evidence: ClauseEvidence, table: ScannedTable, row: DetailRow) -> None:
    field = "单件重量"
    fact = row.fields[field]
    if not isinstance(fact, Read):
        evidence.unread(field, fact)
        return
    number_format = table.sheet.cell(row.row_index, table.column(field)).number_format
    places = weight_decimal_places(fact.raw, number_format)
    if places == 4:
        evidence.met(fact.source)
    else:
        observation = "重量为空或不是数值" if places is None else f"重量保留了{places}位小数"
        requirement = "单件重量必须是四位小数格式"
        evidence.fail(field, requirement, f"{observation}，{requirement}", (fact.source,))


def _materials(evidence: ClauseEvidence, table: ScannedTable, row: DetailRow) -> None:
    for field in SUPPLIER_MATERIAL_FIELDS:
        evidence.require(field, row.fields[field], ("-", "—"))


def _component_status(evidence: ClauseEvidence, table: ScannedTable, row: DetailRow) -> None:
    facts = [row.fields[field] for field in SUPPLIER_STATUS_FIELDS]
    selected = [fact for fact in facts if isinstance(fact, Read) and text(fact.raw).casefold() not in _UNSELECTED]
    unknown = [fact for fact in facts if isinstance(fact, Unread)]
    if len(selected) > 1 or not selected and not unknown:
        evidence.fail("部件状态", "部件状态列必须且仅能勾选一列", f"该部件已勾选{len(selected)}列", fact_sources(*(selected or facts)))
    elif unknown:
        for fact in unknown:
            evidence.unread("部件状态", fact)
    else:
        evidence.met(*fact_sources(*facts))


def _outsourced(evidence: ClauseEvidence, table: ScannedTable, row: DetailRow) -> None:
    marks = (row.fields["外协-国产"], row.fields["外协-进口"])
    if any(isinstance(mark, Read) and not is_blank_token(mark.raw) for mark in marks):
        evidence.allowed("完成PPAP", row.fields["完成PPAP"], _APPROVED)
    elif any(isinstance(mark, Unread) for mark in marks):
        for mark in marks:
            evidence.unread("外协状态", mark)
    else:
        evidence.met(*fact_sources(row.fields["零件号"], *marks), summary="该零件没有外协状态内容。")


@clause("N08:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, "N08:1", PpapDocumentType.SUB_SUPPLIER_LIST, lambda evidence: _supplier_rows(evidence, ("单件重量",), _weight))


@clause("N08:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, "N08:2", PpapDocumentType.SUB_SUPPLIER_LIST, lambda evidence: _supplier_rows(evidence, SUPPLIER_MATERIAL_FIELDS, _materials))


@clause("N08:3", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, "N08:3", PpapDocumentType.SUB_SUPPLIER_LIST, lambda evidence: _supplier_rows(evidence, SUPPLIER_STATUS_FIELDS, _component_status))


@clause("N08:4", formats=STANDARD_TABLE_FORMATS, field_criteria={"完成PPAP": ConditionalCriterion(_APPROVED)})
def clause_4(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, "N08:4", PpapDocumentType.SUB_SUPPLIER_LIST, lambda evidence: _supplier_rows(evidence, ("外协-国产", "外协-进口", "完成PPAP"), _outsourced))
