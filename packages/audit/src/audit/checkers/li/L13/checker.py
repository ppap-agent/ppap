"""Li Auto equipment development and acceptance list."""

from functools import partial

from audit.checker_lib.equipment import EQUIPMENT_ACCEPTANCE, EQUIPMENT_ALIASES, EQUIPMENT_EXCLUDE, EQUIPMENT_PROCESS, EQUIPMENT_SHEETS, EQUIPMENT_VALUE, acceptance, development
from audit.checker_lib.li.proof_shard_a import FORM_BLANKS, Findings, TableLayout, table_grids
from audit.clauses import clause
from audit.kinds import PpapDocumentType
from audit.proofs import DetailRows, EachRow
from audit.tools.carrier_proofs import DOCX_TABLE_FORMATS, EQUIPMENT_DOCX_CONTRACT, CarrierWorkbook, DetailBand, DetailLayout, open_carrier_workbook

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


def _domain(row: EachRow) -> DetailRows:
    return DetailRows(row, FORM_BLANKS, ("编制/日期",), reject_orphans=EQUIPMENT_VALUE)


def _equipment(carrier: CarrierWorkbook, rule: str, domain: DetailRows, group: str) -> DetailLayout:
    columns = domain.row.columns
    fields = columns[1:]
    findings = Findings(carrier, rule)
    candidates, scope = table_grids(carrier, EQUIPMENT)
    findings.add_scope(scope)
    if not candidates:
        findings.missing("设备清单", "未找到设备清单主表", scope.searched_sources, (*EQUIPMENT.titles, EQUIPMENT_PROCESS, group))
    bands = []
    for grid in candidates:
        table = findings.require_table(grid, EQUIPMENT, (EQUIPMENT_PROCESS, group, *fields))
        if table is None:
            continue
        bands.append(DetailBand(grid.sheet, table.header, table.columns, (EQUIPMENT_PROCESS,)))
    return DetailLayout(tuple(bands), tuple(findings.outcomes))


@clause("L13:1", formats=DOCX_TABLE_FORMATS, read=_TABLE, obligations=_domain(development("理想")))
def clause_1(carrier: CarrierWorkbook, rule: str, domain: DetailRows) -> DetailLayout:
    return _equipment(carrier, rule, domain, "设备开发")


@clause("L13:2", formats=DOCX_TABLE_FORMATS, read=_TABLE, obligations=_domain(acceptance("理想")))
def clause_2(carrier: CarrierWorkbook, rule: str, domain: DetailRows) -> DetailLayout:
    return _equipment(carrier, rule, domain, "设备验收")
