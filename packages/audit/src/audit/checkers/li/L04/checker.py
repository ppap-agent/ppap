"""Li Auto supplier list."""

from audit.checker_lib.li.proof_shard_a import (
    MATERIAL_FIELDS,
    SUPPLIER_COLUMNS,
    SUPPLIER_SIGNATURE_LABELS,
    SUPPLIER_STATUS,
)
from audit.clauses import clause
from audit.kinds import PpapDocumentType
from audit.proofs import DecimalPlaces, DetailRows, EachRow, ExactlyOne, InSetExpect, NonEmptyExpect, RowCondition, StructuralPrerequisite
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, DetailTableLayout

_APPROVED = InSetExpect(allowed=("Y",), case_insensitive=True)


def _supplier(row: EachRow, *, continuations: bool = False) -> DetailRows:
    return DetailRows(row, ("", "/", "-", "na"), SUPPLIER_SIGNATURE_LABELS, "after_first" if continuations else "keyed", notes=("注：", "note:"))


_LAYOUT = DetailTableLayout(
    PpapDocumentType.SUB_SUPPLIER_LIST,
    "材料、产品及分供方清单",
    ("主表", "清单", "总成", "电机"),
    tuple(SUPPLIER_COLUMNS.items()),
    ("更新履历", "修订历史", "版本历史", "版本记录", "说明", "template", "模板", "备注"),
    header_rows=20,
    adjacent=(("通过何种质量管理体系认证", "材料供应商名称"),),
)


_STRUCTURE = StructuralPrerequisite(sheet_clause_id="L04:1", table_clause_id="L04:1", table_columns=("零件号", "单件重量"), rows_clause_id="L04:1")


@clause("L04:1", formats=STANDARD_TABLE_FORMATS, obligations=_supplier(EachRow("理想", "零件号", ("单件重量",), DecimalPlaces(4, "numeric_cell"))))
def clause_1() -> DetailTableLayout:
    return _LAYOUT


@clause("L04:2", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=_supplier(EachRow("理想", "零件号", MATERIAL_FIELDS, NonEmptyExpect(blank_tokens=("-", "—")))))
def clause_2() -> DetailTableLayout:
    return _LAYOUT


@clause(
    "L04:3",
    prerequisite=_STRUCTURE,
    formats=STANDARD_TABLE_FORMATS,
    obligations=_supplier(EachRow("理想", "零件号", SUPPLIER_STATUS, ExactlyOne("部件状态", NonEmptyExpect(blank_tokens=("N", "no", "否", "/", "-", "—", "NA", "n/a"))))),
)
def clause_3() -> DetailTableLayout:
    return _LAYOUT


@clause(
    "L04:4",
    prerequisite=_STRUCTURE,
    formats=STANDARD_TABLE_FORMATS,
    obligations=_supplier(EachRow("理想", "零件号", ("完成PPAP",), _APPROVED, when=RowCondition(("外协-国产", "外协-进口"), NonEmptyExpect())), continuations=True),
)
def clause_4() -> DetailTableLayout:
    return _LAYOUT
