"""设备开发与验收清单。"""

from functools import partial

from audit.checker_lib.equipment import EQUIPMENT_ALIASES, EQUIPMENT_EXCLUDE, EQUIPMENT_SHEETS, acceptance, development
from audit.checker_lib.nio.proof_shard_a import WORKBOOK_BLANKS, ClauseEvidence, aliases_match, label_cells, read_table, same_row_header
from audit.clauses import clause
from audit.kinds import PpapDocumentType
from audit.proofs import DetailRows, EachRow
from audit.tools.carrier_proofs import DOCX_TABLE_FORMATS, EQUIPMENT_DOCX_CONTRACT, CarrierWorkbook, DetailLayout, open_carrier_workbook

_TABLE = partial(open_carrier_workbook, doc_type=PpapDocumentType.EQUIPMENT_LIST, docx_contract=EQUIPMENT_DOCX_CONTRACT)


def _lines(row: EachRow) -> DetailRows:
    return DetailRows(row, ("", *WORKBOOK_BLANKS), ("编制/日期",), nonempty="workbook")


def _equipment(carrier: CarrierWorkbook, rule: str, domain: DetailRows, group: str) -> DetailLayout:
    required = domain.row.columns
    evidence = ClauseEvidence(carrier, rule)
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
        return DetailLayout((), tuple(evidence.outcomes))

    bands = []
    for sheet in sheets:
        table = read_table(
            carrier,
            sheet,
            columns,
            required,
            max_header_row=120,
            max_col=120,
            exact=columns.keys(),
            header_only=True,
        )
        if not evidence.table_ready(table, required, EQUIPMENT_ALIASES):
            continue
        group_aliases = EQUIPMENT_ALIASES[group]
        if next(label_cells(sheet, lambda raw: aliases_match(raw, group_aliases), max_rows=table.data_start - 1, max_cols=120), None) is None:
            evidence.missing(f"“{group}”列", f"表头缺少“{group}”", table.scope.searched_sources, labels=group_aliases)
            continue
        bands.append(table.band(EQUIPMENT_ALIASES["产线/工序"]))
    return DetailLayout(tuple(bands), tuple(evidence.outcomes))


@clause("N13:1", formats=DOCX_TABLE_FORMATS, read=_TABLE, obligations=_lines(development("蔚来")))
def clause_1(carrier: CarrierWorkbook, rule: str, domain: DetailRows) -> DetailLayout:
    return _equipment(carrier, rule, domain, "设备开发")


@clause("N13:2", formats=DOCX_TABLE_FORMATS, read=_TABLE, obligations=_lines(acceptance("蔚来")))
def clause_2(carrier: CarrierWorkbook, rule: str, domain: DetailRows) -> DetailLayout:
    return _equipment(carrier, rule, domain, "设备验收")
