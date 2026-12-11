"""Li Auto equipment development and acceptance list."""

from audit.checker_lib.li.proof_shard_a import (
    EQUIPMENT,
    EQUIPMENT_ACCEPTANCE,
    EQUIPMENT_BLANKS,
    EQUIPMENT_DEVELOPMENT,
    EQUIPMENT_PROCESS,
    FORM_BLANKS,
    Findings,
    Table,
    compact,
    open_report,
    present,
    rule_text,
    table_grids,
)
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.kinds import PpapDocumentType
from audit.proofs import ClauseProof
from audit.tools.carrier_proofs import DOCX_TABLE_FORMATS, EQUIPMENT_DOCX_CONTRACT, issue_proof
from documents.original import Original

_PROCESS = EQUIPMENT_PROCESS
_STATUS, *_ACTIONS = EQUIPMENT_ACCEPTANCE


def _equipment(doc: Original, batch: GroupContextInput, *, development: bool) -> ClauseProof | PreparedProof:
    rule = rule_text(doc, batch, "L13:1" if development else "L13:2")
    group = "设备开发" if development else "设备验收"
    fields = EQUIPMENT_DEVELOPMENT if development else EQUIPMENT_ACCEPTANCE
    with open_report(doc, doc_type=PpapDocumentType.EQUIPMENT_LIST, docx_contract=EQUIPMENT_DOCX_CONTRACT) as carrier:
        if carrier.issue:
            return issue_proof(carrier, rule_text=rule, requirement="原件应包含一张可唯一识别的设备开发及验收主表")
        findings = Findings(carrier, rule)
        candidates, scope = table_grids(carrier, EQUIPMENT)
        findings.add_scope(scope)
        if not candidates:
            findings.missing("设备清单", "未找到设备清单主表", scope.searched_sources, (*EQUIPMENT.titles, _PROCESS, group))
        any_process = False
        for grid in candidates:
            table = findings.require_table(grid, EQUIPMENT, (_PROCESS, group, *fields))
            if table is not None:
                any_process |= _check_rows(findings, table, fields, development=development)
        if not any_process and candidates and not findings.outcomes:
            findings.defect(_PROCESS, "设备清单应至少填写一条产线或工序", "未识别到任何有效的“产线/工序”数据行", *findings.searched)
        return findings.finish()


def _check_rows(findings: Findings, table: Table, fields: tuple[str, ...], *, development: bool) -> bool:
    any_process = False
    for row in table.rows(_PROCESS, stops=("编制/日期",), expand_anchor=True):
        process = findings.read(_PROCESS, table.cell(row, _PROCESS))
        if process is None:
            continue
        if compact(process.raw).lower() == compact(_PROCESS).lower():
            continue
        if not present(process, FORM_BLANKS):
            orphaned = []
            for role in fields:
                fact = findings.read(role, table.cell(row, role))
                if fact is not None and present(fact, EQUIPMENT_BLANKS):
                    orphaned.append(fact.source)
            if orphaned:
                findings.defect(_PROCESS, "未填写产线/工序的行应留空相关列", "产线/工序为空，同行仍填写了设备信息", process.source, *orphaned)
            continue

        any_process = True
        if development:
            for role in fields:
                findings.nonempty(role, table.cell(row, role), EQUIPMENT_BLANKS)
        else:
            status = table.cell(row, _STATUS)
            findings.nonempty(_STATUS, status, EQUIPMENT_BLANKS)
            if present(status, EQUIPMENT_BLANKS):
                known = findings.read(_STATUS, status)
                if known is not None and compact(known.raw) in {"不通过", "条件通过"}:
                    for role in _ACTIONS:
                        findings.nonempty(role, table.cell(row, role), EQUIPMENT_BLANKS)
    return any_process


@clause("L13:1", formats=DOCX_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _equipment(doc, batch, development=True)


@clause("L13:2", formats=DOCX_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _equipment(doc, batch, development=False)
