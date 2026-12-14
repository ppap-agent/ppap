"""年度试验要求。"""

from audit.checker_lib.annual import ANNUAL_ANCHORS, QUALITY, SUPPLIER, VEHICLE, WRITTEN, annual_layout, frequency, requirements
from audit.clauses import clause
from audit.proofs import ContainsDigit, ReportHeader, StructuralPrerequisite, WrittenColumn
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, ReportLayout

_LAYOUT = annual_layout(ANNUAL_ANCHORS, exact_title=True)
_DETAIL = annual_layout(ANNUAL_ANCHORS, exact_title=True, empty_run=6)


_FREQUENCY = frequency("蔚来")

_STRUCTURE = StructuralPrerequisite(sheet_clause_id="N16:1")
_REQUIREMENT_STRUCTURE = StructuralPrerequisite(sheet_clause_id="N16:1", table_clause_id="N16:2", table_columns=_FREQUENCY.columns)


@clause("N16:1", formats=STANDARD_TABLE_FORMATS, obligations=ReportHeader("蔚来", {"质量等级": QUALITY}))
def quality_level_is_a_listed_level() -> ReportLayout:
    return _LAYOUT


@clause("N16:2", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=_FREQUENCY)
def test_frequency_matches_item() -> ReportLayout:
    return _DETAIL


@clause("N16:3", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=ReportHeader("蔚来", {"供应商名称": SUPPLIER}))
def supplier_name_is_code_dash_full_name() -> ReportLayout:
    return _LAYOUT


@clause("N16:4", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=WrittenColumn("蔚来", "样本数量", WRITTEN, ContainsDigit()))
def sample_quantity_has_a_digit() -> ReportLayout:
    return _LAYOUT


@clause("N16:5", prerequisite=_REQUIREMENT_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=requirements("蔚来"))
def test_requirement_columns_filled() -> ReportLayout:
    return _DETAIL


@clause("N16:6", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=ReportHeader("蔚来", {"车型": VEHICLE}))
def vehicle_model_is_filled() -> ReportLayout:
    return _LAYOUT
