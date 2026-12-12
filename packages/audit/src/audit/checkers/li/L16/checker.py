"""Li Auto L16 零部件年度试验要求: each clause is a declared check proved over the carrier workbook."""

from audit.checker_lib.li.proof_shard_d import FREQUENCY_CRITERIA, annual_rule_2, annual_rule_4, annual_rule_5, annual_sheets
from audit.checker_lib.report_headers import ANNUAL_REPORT, QUALITY, SUPPLIER, VEHICLE, annual_fields
from audit.clauses import clause, clause_rule_text
from audit.contracts import GroupContextInput
from audit.proofs import EachCriterion
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedFields
from documents.original import Original


@clause("L16:1", formats=STANDARD_TABLE_FORMATS, read=ANNUAL_REPORT, obligations=EachCriterion("理想", ("质量等级",), QUALITY))
def clause_1(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return annual_fields(carrier, rule, role, *annual_sheets(carrier))


@clause("L16:2", formats=STANDARD_TABLE_FORMATS, field_criteria={"测试频率": FREQUENCY_CRITERIA})
def clause_2(doc: Original, batch: GroupContextInput):
    return annual_rule_2(doc, clause_rule_text(doc, batch, customer="理想"))


@clause("L16:3", formats=STANDARD_TABLE_FORMATS, read=ANNUAL_REPORT, obligations=EachCriterion("理想", ("供应商名称",), SUPPLIER))
def clause_3(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return annual_fields(carrier, rule, role, *annual_sheets(carrier))


@clause("L16:4", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput):
    return annual_rule_4(doc, clause_rule_text(doc, batch, customer="理想"))


@clause("L16:5", formats=STANDARD_TABLE_FORMATS)
def clause_5(doc: Original, batch: GroupContextInput):
    return annual_rule_5(doc, clause_rule_text(doc, batch, customer="理想"))


@clause("L16:6", formats=STANDARD_TABLE_FORMATS, read=ANNUAL_REPORT, obligations=EachCriterion("理想", ("车型",), VEHICLE))
def clause_6(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return annual_fields(carrier, rule, role, *annual_sheets(carrier))
