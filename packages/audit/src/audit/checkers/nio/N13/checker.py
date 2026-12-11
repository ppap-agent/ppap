"""设备开发与验收清单。"""

from audit.checker_lib.nio.proof_shard_a import (
    EQUIPMENT_ACCEPTANCE,
    EQUIPMENT_ALIASES,
    EQUIPMENT_BLANKS,
    EQUIPMENT_DEVELOPMENT,
    EQUIPMENT_EXCLUDE,
    EQUIPMENT_SHEETS,
    WORKBOOK_BLANKS,
    ClauseEvidence,
    aliases_match,
    check_workbook,
    label_cells,
    read_table,
    same_row_header,
    text,
)
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.kinds import PpapDocumentType
from audit.models import EvidenceSource
from audit.proofs import ClauseProof, is_blank_token
from audit.tools.audit_ir import Read, Unread
from audit.tools.carrier_proofs import DOCX_TABLE_FORMATS, EQUIPMENT_DOCX_CONTRACT
from documents.original import Original


def _equipment(evidence: ClauseEvidence, *, development: bool) -> None:
    carrier = evidence.carrier
    group = "设备开发" if development else "设备验收"
    required = ("产线/工序", *(EQUIPMENT_DEVELOPMENT if development else EQUIPMENT_ACCEPTANCE))
    # Group headers can span several children. Locate their labels separately
    # so the individual data columns retain their own coordinates.
    columns = {role: aliases for role, aliases in EQUIPMENT_ALIASES.items() if role not in {"设备开发", "设备验收"}}
    sheets, scope = carrier.select_sheets(include=EQUIPMENT_SHEETS, exclude=EQUIPMENT_EXCLUDE, max_anchor_rows=120, max_anchor_cols=120)
    if not sheets:
        eligible, _ = carrier.select_sheets(exclude=EQUIPMENT_EXCLUDE, fallback_all=True)
        anchors = {role: EQUIPMENT_ALIASES[role] for role in ("产线/工序", "设备开发", "设备验收")}
        sheets = same_row_header(eligible, anchors, min_hits=2, max_rows=120, max_cols=120)
    if not sheets:
        evidence.missing("设备开发/验收清单", "未找到设备开发或验收清单表", scope.searched_sources, labels=(*EQUIPMENT_SHEETS, "产线/工序"))
        return

    seen_line = False
    unconfirmed_line = False
    searched: list[EvidenceSource] = []
    for sheet in sheets:
        table = read_table(
            carrier,
            sheet,
            columns,
            required,
            max_header_row=120,
            max_col=120,
            exact=columns.keys(),
            inherit=("产线/工序",),
            stop=("编制/日期",),
        )
        if not evidence.table_ready(table, required, EQUIPMENT_ALIASES):
            unconfirmed_line = True
            continue
        group_aliases = EQUIPMENT_ALIASES[group]
        if next(label_cells(sheet, lambda raw: aliases_match(raw, group_aliases), max_rows=table.data_start - 1, max_cols=120), None) is None:
            evidence.missing(f"“{group}”列", f"表头缺少“{group}”", table.scope.searched_sources, labels=group_aliases)
            unconfirmed_line = True
            continue
        searched.extend(table.scope.searched_sources)
        unconfirmed_line |= any(gap.scope_label == "明细表行数" for gap in table.scope.unread)
        for row in table.rows:
            line = row.fields["产线/工序"]
            if isinstance(line, Unread):
                evidence.unread("产线/工序", line)
                unconfirmed_line = True
            if not isinstance(line, Read) or is_blank_token(line.raw, blank_tokens=WORKBOOK_BLANKS):
                continue
            seen_line = True
            if development:
                for field in EQUIPMENT_DEVELOPMENT:
                    evidence.require(field, row.fields[field], EQUIPMENT_BLANKS)
            else:
                result = row.fields["验收结果"]
                evidence.require("验收结果", result, EQUIPMENT_BLANKS)
                if isinstance(result, Read) and text(result.raw) in {"不通过", "条件通过"}:
                    for field in ("整改措施", "整改计划"):
                        evidence.require(field, row.fields[field], EQUIPMENT_BLANKS)
    if not seen_line and not unconfirmed_line:
        evidence.missing("产线/工序数据行", "未识别到任何有效的“产线/工序”数据行", searched, labels=("产线/工序",))


@clause("N13:1", formats=DOCX_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, "N13:1", PpapDocumentType.EQUIPMENT_LIST, lambda evidence: _equipment(evidence, development=True), docx_contract=EQUIPMENT_DOCX_CONTRACT)


@clause("N13:2", formats=DOCX_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return check_workbook(doc, batch, "N13:2", PpapDocumentType.EQUIPMENT_LIST, lambda evidence: _equipment(evidence, development=False), docx_contract=EQUIPMENT_DOCX_CONTRACT)
