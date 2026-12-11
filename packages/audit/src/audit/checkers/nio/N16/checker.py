"""NIO N16 零部件年度试验要求: each clause reads every annual test requirements sheet and returns a proof over located cells."""

from audit.checker_lib.nio.proof_shard_d import (
    ANNUAL_FREQUENCY,
    ANNUAL_REQUIREMENTS,
    ANNUAL_SAMPLES,
    FREQUENCY_CRITERIA,
    QUALITY_LEVEL,
    annual_columns,
    annual_field,
    check_frequency,
    check_requirement_columns,
    check_sample_count,
    check_supplier_format,
    check_vehicle_filled,
    filled_either,
)
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.proofs import ClauseProof
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from documents.original import Original

Result = ClauseProof | PreparedProof


@clause("N16:1", formats=STANDARD_TABLE_FORMATS, field_criteria={"质量等级": QUALITY_LEVEL})
def quality_level_is_a_listed_level(doc: Original, batch: GroupContextInput) -> Result:
    return annual_field(doc, batch, "N16:1", "质量等级", ("质量等级",), QUALITY_LEVEL, "年度试验要求表格须含“质量等级”字段", "是否为“关键件”、“重要件”、“一般件”之一")


@clause("N16:2", formats=STANDARD_TABLE_FORMATS, field_criteria={"测试频率": FREQUENCY_CRITERIA})
def test_frequency_matches_item(doc: Original, batch: GroupContextInput) -> Result:
    keep = filled_either("试验项目", "测试频率")
    return annual_columns(doc, batch, "N16:2", ANNUAL_FREQUENCY, check_frequency, empty="“试验项目”或“测试频率”有内容的行", quotes=("缺少“试验项目”或“测试频率”列时不通过",), keep=keep)


@clause("N16:3", formats=STANDARD_TABLE_FORMATS)
def supplier_name_is_code_dash_full_name(doc: Original, batch: GroupContextInput) -> Result:
    return annual_field(doc, batch, "N16:3", "供应商名称", ("供应商名称", "供应商代码-全称"), check_supplier_format, "年度试验要求表格须含“供应商名称”字段", "供应商名称内容必填")


@clause("N16:4", formats=STANDARD_TABLE_FORMATS)
def sample_quantity_has_a_digit(doc: Original, batch: GroupContextInput) -> Result:
    keep = filled_either("样本数量")
    return annual_columns(
        doc, batch, "N16:4", ANNUAL_SAMPLES, check_sample_count, empty="填写的“样本数量”单元格", quotes=("识别是否有“样本数量”列，如果没有则该项判定为NG",), stop=("签署栏",), keep=keep
    )


@clause("N16:5", formats=STANDARD_TABLE_FORMATS)
def test_requirement_columns_filled(doc: Original, batch: GroupContextInput) -> Result:
    keep = filled_either("试验项目", "试验要求", "试验标准/方法")
    return annual_columns(doc, batch, "N16:5", ANNUAL_REQUIREMENTS, check_requirement_columns, empty="三列任一列有内容的行", quotes=("三列，如果没有则不通过",), keep=keep)


@clause("N16:6", formats=STANDARD_TABLE_FORMATS)
def vehicle_model_is_filled(doc: Original, batch: GroupContextInput) -> Result:
    return annual_field(doc, batch, "N16:6", "车型", ("车型",), check_vehicle_filled, "年度试验要求表格须含“车型”字段", "不为空则通过")
