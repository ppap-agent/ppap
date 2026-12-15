"""材料、产品及分供方清单。"""

from audit.checker_lib.nio.proof_shard_a import (
    SUPPLIER_ALIASES,
    SUPPLIER_EXCLUDE,
    SUPPLIER_MATERIAL_FIELDS,
    SUPPLIER_SHEETS,
    SUPPLIER_STATUS_FIELDS,
)
from audit.clauses import clause
from audit.kinds import PpapDocumentType
from audit.proofs import DecimalPlaces, DetailRows, EachRow, ExactlyOne, InSetExpect, NonEmptyExpect, RowCondition, StructuralPrerequisite
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, DetailTableLayout

_APPROVED = InSetExpect(allowed=("Y",), case_insensitive=True)


def _parts(row: EachRow) -> DetailRows:
    return DetailRows(row, ("", "/", "-", "—", "na"), (), spanning_notes=("注：", "注:", "note:", "签字", "signature"))


_LAYOUT = DetailTableLayout(PpapDocumentType.SUB_SUPPLIER_LIST, "材料、产品及分供方清单", SUPPLIER_SHEETS, tuple(SUPPLIER_ALIASES.items()), SUPPLIER_EXCLUDE, header_rows=20, fallback_header_hits=2)


_STRUCTURE = StructuralPrerequisite(sheet_clause_id="N08:1", table_clause_id="N08:1", table_columns=("零件号", "单件重量"), rows_clause_id="N08:1")


@clause("N08:1", formats=STANDARD_TABLE_FORMATS, obligations=_parts(EachRow("蔚来", "零件号", ("单件重量",), DecimalPlaces(4, "numeric_cell"))))
def clause_1() -> DetailTableLayout:
    return _LAYOUT


@clause("N08:2", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=_parts(EachRow("蔚来", "零件号", SUPPLIER_MATERIAL_FIELDS, NonEmptyExpect(blank_tokens=("-", "—")))))
def clause_2() -> DetailTableLayout:
    return _LAYOUT


@clause(
    "N08:3",
    prerequisite=_STRUCTURE,
    formats=STANDARD_TABLE_FORMATS,
    obligations=_parts(EachRow("蔚来", "零件号", SUPPLIER_STATUS_FIELDS, ExactlyOne("部件状态", NonEmptyExpect(blank_tokens=("N", "否", "/", "-", "NA"))))),
)
def clause_3() -> DetailTableLayout:
    return _LAYOUT


@clause(
    "N08:4",
    prerequisite=_STRUCTURE,
    formats=STANDARD_TABLE_FORMATS,
    obligations=_parts(EachRow("蔚来", "零件号", ("完成PPAP",), _APPROVED, when=RowCondition(("外协-国产", "外协-进口"), NonEmptyExpect()))),
)
def clause_4() -> DetailTableLayout:
    return _LAYOUT
