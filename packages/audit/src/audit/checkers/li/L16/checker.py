"""Li Auto L16 零部件年度试验要求: each clause is a declared check proved over the carrier workbook."""

from audit.checker_lib.annual import details, frequency, requirements, samples
from audit.checker_lib.li.proof_shard_d import annual_sheets
from audit.checker_lib.report_headers import ANNUAL_REPORT, QUALITY, SUPPLIER, VEHICLE, annual_fields
from audit.clauses import clause
from audit.proofs import ContainsDigit, EachCriterion
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedFields, SelectedRows


@clause("L16:1", formats=STANDARD_TABLE_FORMATS, read=ANNUAL_REPORT, obligations=EachCriterion("理想", ("质量等级",), QUALITY))
def clause_1(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return annual_fields(carrier, rule, role, *annual_sheets(carrier))


@clause("L16:2", formats=STANDARD_TABLE_FORMATS, read=ANNUAL_REPORT, obligations=frequency("理想"))
def clause_2(carrier: CarrierWorkbook, rule: str, roles: tuple[str, ...]) -> SelectedRows:
    return details(carrier, rule, roles, *annual_sheets(carrier))


@clause("L16:3", formats=STANDARD_TABLE_FORMATS, read=ANNUAL_REPORT, obligations=EachCriterion("理想", ("供应商名称",), SUPPLIER))
def clause_3(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return annual_fields(carrier, rule, role, *annual_sheets(carrier))


@clause("L16:4", formats=STANDARD_TABLE_FORMATS, read=ANNUAL_REPORT, obligations=EachCriterion("理想", ("样本数量",), ContainsDigit()))
def clause_4(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return samples(carrier, rule, role, *annual_sheets(carrier))


@clause("L16:5", formats=STANDARD_TABLE_FORMATS, read=ANNUAL_REPORT, obligations=requirements("理想"))
def clause_5(carrier: CarrierWorkbook, rule: str, roles: tuple[str, ...]) -> SelectedRows:
    return details(carrier, rule, roles, *annual_sheets(carrier))


@clause("L16:6", formats=STANDARD_TABLE_FORMATS, read=ANNUAL_REPORT, obligations=EachCriterion("理想", ("车型",), VEHICLE))
def clause_6(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return annual_fields(carrier, rule, role, *annual_sheets(carrier))
