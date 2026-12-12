"""NIO N16 零部件年度试验要求: each clause reads every annual test requirements sheet and returns a proof over located cells."""

from audit.checker_lib.nio.proof_shard_d import (
    ANNUAL_FREQUENCY,
    ANNUAL_REQUIREMENTS,
    ANNUAL_SAMPLES,
    FREQUENCY_CRITERIA,
    annual_columns,
    annual_sheets,
    check_frequency,
    check_requirement_columns,
    check_sample_count,
)
from audit.checker_lib.report_headers import ANNUAL_REPORT, QUALITY, SUPPLIER, VEHICLE, annual_fields
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.proofs import ClauseProof, EachCriterion
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedFields
from documents.original import Original

Result = ClauseProof | PreparedProof


@clause("N16:1", formats=STANDARD_TABLE_FORMATS, read=ANNUAL_REPORT, obligations=EachCriterion("蔚来", ("质量等级",), QUALITY))
def quality_level_is_a_listed_level(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return annual_fields(carrier, rule, role, *annual_sheets(carrier))


@clause("N16:2", formats=STANDARD_TABLE_FORMATS, field_criteria={"测试频率": FREQUENCY_CRITERIA})
def test_frequency_matches_item(doc: Original, batch: GroupContextInput) -> Result:
    return annual_columns(doc, batch, "N16:2", ANNUAL_FREQUENCY, check_frequency, empty="“试验项目”或“测试频率”有内容的行", quotes=("缺少“试验项目”或“测试频率”列时不通过",), stop_after_empty=6)


@clause("N16:3", formats=STANDARD_TABLE_FORMATS, read=ANNUAL_REPORT, obligations=EachCriterion("蔚来", ("供应商名称",), SUPPLIER))
def supplier_name_is_code_dash_full_name(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return annual_fields(carrier, rule, role, *annual_sheets(carrier))


@clause("N16:4", formats=STANDARD_TABLE_FORMATS)
def sample_quantity_has_a_digit(doc: Original, batch: GroupContextInput) -> Result:
    return annual_columns(doc, batch, "N16:4", ANNUAL_SAMPLES, check_sample_count, empty="填写的“样本数量”单元格", quotes=("识别是否有“样本数量”列，如果没有则该项判定为NG",), stop=("签署栏",))


@clause("N16:5", formats=STANDARD_TABLE_FORMATS)
def test_requirement_columns_filled(doc: Original, batch: GroupContextInput) -> Result:
    return annual_columns(doc, batch, "N16:5", ANNUAL_REQUIREMENTS, check_requirement_columns, empty="三列任一列有内容的行", quotes=("三列，如果没有则不通过",), stop_after_empty=6)


@clause("N16:6", formats=STANDARD_TABLE_FORMATS, read=ANNUAL_REPORT, obligations=EachCriterion("蔚来", ("车型",), VEHICLE))
def vehicle_model_is_filled(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return annual_fields(carrier, rule, role, *annual_sheets(carrier))
