"""年度试验要求。"""

from audit.checker_lib.annual import QUALITY, SUPPLIER, VEHICLE, WRITTEN, annual_layout, frequency, requirements
from audit.clauses import clause
from audit.proofs import ContainsDigit, ReportHeader, StructuralPrerequisite, WrittenColumn
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, ReportLayout

_LAYOUT = annual_layout(("零部件年度试验要求", "试验要求栏"))


_FREQUENCY = frequency("理想")

_STRUCTURE = StructuralPrerequisite(sheet_clause_id="L16:1")
_REQUIREMENT_STRUCTURE = StructuralPrerequisite(sheet_clause_id="L16:1", table_clause_id="L16:2", table_columns=_FREQUENCY.columns)


@clause("L16:1", formats=STANDARD_TABLE_FORMATS, obligations=ReportHeader("理想", {"质量等级": QUALITY}))
def clause_1() -> ReportLayout:
    return _LAYOUT


@clause("L16:2", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=_FREQUENCY)
def clause_2() -> ReportLayout:
    return _LAYOUT


@clause("L16:3", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=ReportHeader("理想", {"供应商名称": SUPPLIER}))
def clause_3() -> ReportLayout:
    return _LAYOUT


@clause("L16:4", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=WrittenColumn("理想", "样本数量", WRITTEN, ContainsDigit()))
def clause_4() -> ReportLayout:
    return _LAYOUT


@clause("L16:5", prerequisite=_REQUIREMENT_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=requirements("理想"))
def clause_5() -> ReportLayout:
    return _LAYOUT


@clause("L16:6", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=ReportHeader("理想", {"车型": VEHICLE}))
def clause_6() -> ReportLayout:
    return _LAYOUT
