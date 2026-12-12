"""Li Auto equipment development and acceptance list."""

from functools import partial

from audit.checker_lib.equipment import EQUIPMENT_ACCEPTANCE, EQUIPMENT_ALIASES, EQUIPMENT_EXCLUDE, EQUIPMENT_PROCESS, EQUIPMENT_SHEETS, EQUIPMENT_VALUE, acceptance, development
from audit.checker_lib.li.proof_shard_a import FORM_BLANKS, Findings, TableLayout, compact, present, table_grids
from audit.clauses import clause
from audit.kinds import PpapDocumentType
from audit.tools.carrier_proofs import DOCX_TABLE_FORMATS, EQUIPMENT_DOCX_CONTRACT, CarrierWorkbook, SelectedRows, open_carrier_workbook
from audit.tools.layout_extractors import DetailRow

_TABLE = partial(open_carrier_workbook, doc_type=PpapDocumentType.EQUIPMENT_LIST, docx_contract=EQUIPMENT_DOCX_CONTRACT)
EQUIPMENT = TableLayout(
    EQUIPMENT_SHEETS,
    EQUIPMENT_EXCLUDE,
    EQUIPMENT_ALIASES,
    (EQUIPMENT_PROCESS, "设备开发", "设备验收", *EQUIPMENT_ACCEPTANCE),
    2,
    120,
    120,
    3,
)


def _equipment(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...], group: str) -> SelectedRows:
    fields = columns[1:]
    findings = Findings(carrier, rule)
    candidates, scope = table_grids(carrier, EQUIPMENT)
    findings.add_scope(scope)
    if not candidates:
        findings.missing("设备清单", "未找到设备清单主表", scope.searched_sources, (*EQUIPMENT.titles, EQUIPMENT_PROCESS, group))
    rows = []
    for grid in candidates:
        table = findings.require_table(grid, EQUIPMENT, (EQUIPMENT_PROCESS, group, *fields))
        if table is None:
            continue
        for row in table.rows(EQUIPMENT_PROCESS, stops=("编制/日期",), expand_anchor=True):
            process = findings.read(EQUIPMENT_PROCESS, table.cell(row, EQUIPMENT_PROCESS))
            if process is None:
                continue
            if compact(process.raw).lower() == compact(EQUIPMENT_PROCESS).lower():
                continue
            if not present(process, FORM_BLANKS):
                orphaned = []
                for role in fields:
                    fact = findings.read(role, table.cell(row, role))
                    if fact is not None and not EQUIPMENT_VALUE.is_violated_by(str(fact.raw)):
                        orphaned.append(fact.source)
                if orphaned:
                    findings.defect(EQUIPMENT_PROCESS, "未填写产线/工序的行应留空相关列", "产线/工序为空，同行仍填写了设备信息", process.source, *orphaned)
                continue

            facts = {role: carrier.translate_fact(table.cell(row, role)) for role in columns}
            rows.append((f"{grid.sheet.title}!R{row}", DetailRow(row, facts, {})))
    if not rows and candidates and not findings.outcomes:
        findings.defect(EQUIPMENT_PROCESS, "设备清单应至少填写一条产线或工序", "未识别到任何有效的“产线/工序”数据行", *findings.searched)
    return SelectedRows(tuple(rows), tuple(findings.outcomes))


@clause("L13:1", formats=DOCX_TABLE_FORMATS, read=_TABLE, obligations=development("理想"))
def clause_1(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _equipment(carrier, rule, columns, "设备开发")


@clause("L13:2", formats=DOCX_TABLE_FORMATS, read=_TABLE, obligations=acceptance("理想"))
def clause_2(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _equipment(carrier, rule, columns, "设备验收")
