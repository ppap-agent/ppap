"""Li Auto L14 生产系统产能评估报告: each clause is a declared check proved over the carrier workbook."""

from dataclasses import replace
from typing import Any

from audit.checker_lib.capacity import CONCLUSION, FOLLOW_UP, JPH, MONTHLY, RISK, RISK_PHRASES, YIELD
from audit.checker_lib.li.proof_shard_d import CAPACITY_LINE, CAPACITY_ROW_COLUMNS, capacity_fields, capacity_rows
from audit.checker_lib.report_headers import CAPACITY_FIELDS, CAPACITY_REPORT, required
from audit.clauses import clause
from audit.proofs import EachRow, NonEmptyExpect, RowCalculation, RowSummary
from audit.tools.audit_ir import RawFact
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedRows


@clause("L14:1", formats=STANDARD_TABLE_FORMATS, read=CAPACITY_REPORT, obligations=required("理想", CAPACITY_FIELDS))
def clause_1(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return capacity_fields(carrier, roles)


@clause("L14:2", formats=STANDARD_TABLE_FORMATS, read=CAPACITY_REPORT, obligations=EachRow("理想", CAPACITY_LINE, CAPACITY_ROW_COLUMNS[1:], NonEmptyExpect()))
def clause_2(carrier: CarrierWorkbook, rule: str, roles: tuple[str, ...]) -> SelectedRows:
    return capacity_rows(carrier, rule, roles)


@clause("L14:3", formats=STANDARD_TABLE_FORMATS, read=CAPACITY_REPORT, obligations=RowSummary("理想", None, RISK, CONCLUSION, RISK_PHRASES, FOLLOW_UP, NonEmptyExpect(), always_follow_up=False))
def clause_3(carrier: CarrierWorkbook, rule: str, roles: tuple[str, ...]) -> SelectedRows:
    return capacity_rows(carrier, rule, roles)


@clause("L14:4", formats=STANDARD_TABLE_FORMATS, read=CAPACITY_REPORT, obligations=RowCalculation("理想", CAPACITY_LINE, YIELD, percentages=("良率",), pdf_rounding=True, grouped_numbers=True))
def clause_4(carrier: CarrierWorkbook, rule: str, roles: tuple[str, ...]) -> SelectedRows:
    return capacity_rows(carrier, rule, roles)


@clause("L14:5", formats=STANDARD_TABLE_FORMATS, read=CAPACITY_REPORT, obligations=RowCalculation("理想", CAPACITY_LINE, JPH, percentages=(), pdf_rounding=True, grouped_numbers=True))
def clause_5(carrier: CarrierWorkbook, rule: str, roles: tuple[str, ...]) -> SelectedRows:
    return capacity_rows(carrier, rule, roles)


@clause(
    "L14:6",
    formats=STANDARD_TABLE_FORMATS,
    read=CAPACITY_REPORT,
    obligations=RowCalculation(
        "理想", CAPACITY_LINE, replace(MONTHLY, displayed_factors=(JPH.result, "累积良率"), cross_check=JPH), percentages=("累积良率",), pdf_rounding=True, grouped_numbers=True
    ),
)
def clause_6(carrier: CarrierWorkbook, rule: str, roles: tuple[str, ...]) -> SelectedRows:
    return capacity_rows(carrier, rule, roles)
