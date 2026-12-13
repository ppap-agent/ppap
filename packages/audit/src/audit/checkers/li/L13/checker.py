"""Li Auto equipment development and acceptance list."""

from audit.checker_lib.equipment import EQUIPMENT_VALUE, acceptance, development, equipment
from audit.checker_lib.li.proof_shard_a import FORM_BLANKS
from audit.clauses import clause
from audit.proofs import DetailRows, EachRow
from audit.tools.carrier_proofs import DOCX_TABLE_FORMATS, DetailTableLayout


def _domain(row: EachRow) -> DetailRows:
    return DetailRows(row, FORM_BLANKS, ("编制/日期",), reject_orphans=EQUIPMENT_VALUE, nonempty="workbook")


@clause("L13:1", formats=DOCX_TABLE_FORMATS, obligations=_domain(development("理想")))
def clause_1() -> DetailTableLayout:
    return equipment("设备开发")


@clause("L13:2", formats=DOCX_TABLE_FORMATS, obligations=_domain(acceptance("理想")))
def clause_2() -> DetailTableLayout:
    return equipment("设备验收")
