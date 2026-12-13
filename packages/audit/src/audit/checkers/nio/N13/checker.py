"""设备开发与验收清单。"""

from audit.checker_lib.equipment import acceptance, development, equipment
from audit.checker_lib.nio.proof_shard_a import WORKBOOK_BLANKS
from audit.clauses import clause
from audit.proofs import DetailRows, EachRow
from audit.tools.carrier_proofs import DOCX_TABLE_FORMATS, DetailTableLayout


def _lines(row: EachRow) -> DetailRows:
    return DetailRows(row, ("", *WORKBOOK_BLANKS), ("编制/日期",), nonempty="workbook")


@clause("N13:1", formats=DOCX_TABLE_FORMATS, obligations=_lines(development("蔚来")))
def clause_1() -> DetailTableLayout:
    return equipment("设备开发")


@clause("N13:2", formats=DOCX_TABLE_FORMATS, obligations=_lines(acceptance("蔚来")))
def clause_2() -> DetailTableLayout:
    return equipment("设备验收")
