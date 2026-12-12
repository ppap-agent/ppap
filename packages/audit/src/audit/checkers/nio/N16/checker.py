"""NIO N16 零部件年度试验要求: each clause reads every annual test requirements sheet and returns a proof over located cells."""

from audit.checker_lib.annual import details, frequency, requirements, samples
from audit.checker_lib.nio.proof_shard_d import annual_sheets
from audit.checker_lib.report_headers import ANNUAL_REPORT, QUALITY, SUPPLIER, VEHICLE, annual_fields
from audit.clauses import clause
from audit.proofs import ContainsDigit, EachCriterion
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedFields, SelectedRows


@clause("N16:1", formats=STANDARD_TABLE_FORMATS, read=ANNUAL_REPORT, obligations=EachCriterion("蔚来", ("质量等级",), QUALITY))
def quality_level_is_a_listed_level(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return annual_fields(carrier, rule, role, *annual_sheets(carrier))


@clause("N16:2", formats=STANDARD_TABLE_FORMATS, read=ANNUAL_REPORT, obligations=frequency("蔚来"))
def test_frequency_matches_item(carrier: CarrierWorkbook, rule: str, roles: tuple[str, ...]) -> SelectedRows:
    return details(carrier, rule, roles, *annual_sheets(carrier), stop_after_empty=6)


@clause("N16:3", formats=STANDARD_TABLE_FORMATS, read=ANNUAL_REPORT, obligations=EachCriterion("蔚来", ("供应商名称",), SUPPLIER))
def supplier_name_is_code_dash_full_name(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return annual_fields(carrier, rule, role, *annual_sheets(carrier))


@clause("N16:4", formats=STANDARD_TABLE_FORMATS, read=ANNUAL_REPORT, obligations=EachCriterion("蔚来", ("样本数量",), ContainsDigit()))
def sample_quantity_has_a_digit(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return samples(carrier, rule, role, *annual_sheets(carrier))


@clause("N16:5", formats=STANDARD_TABLE_FORMATS, read=ANNUAL_REPORT, obligations=requirements("蔚来"))
def test_requirement_columns_filled(carrier: CarrierWorkbook, rule: str, roles: tuple[str, ...]) -> SelectedRows:
    return details(carrier, rule, roles, *annual_sheets(carrier), stop_after_empty=6)


@clause("N16:6", formats=STANDARD_TABLE_FORMATS, read=ANNUAL_REPORT, obligations=EachCriterion("蔚来", ("车型",), VEHICLE))
def vehicle_model_is_filled(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return annual_fields(carrier, rule, role, *annual_sheets(carrier))
