"""NIO N14 生产系统产能评估报告: each clause reads the capacity evaluation sheet and returns a proof over located cells."""

from typing import Any

from audit.checker_lib.capacity import CONCLUSION, FOLLOW_UP, JPH, MONTHLY, RISK, RISK_PHRASES, YIELD
from audit.checker_lib.nio.proof_shard_d import CAPACITY_ALL_COLUMNS, CAPACITY_ANCHOR, CAPACITY_BLANK, capacity_fields, capacity_rows
from audit.checker_lib.report_headers import CAPACITY_FIELDS, CAPACITY_REPORT, required
from audit.clauses import PreparedProof, clause
from audit.proofs import ClauseProof, EachRow, NonEmptyExpect, RowCalculation, RowSummary
from audit.tools.audit_ir import RawFact
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedRows

Result = ClauseProof | PreparedProof


@clause("N14:1", formats=STANDARD_TABLE_FORMATS, read=CAPACITY_REPORT, obligations=required("蔚来", CAPACITY_FIELDS, CAPACITY_BLANK))
def header_fields_filled(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return capacity_fields(carrier, roles)


@clause("N14:2", formats=STANDARD_TABLE_FORMATS, read=CAPACITY_REPORT, obligations=EachRow("蔚来", CAPACITY_ANCHOR, CAPACITY_ALL_COLUMNS[1:], NonEmptyExpect(blank_tokens=CAPACITY_BLANK)))
def capacity_rows_filled(carrier: CarrierWorkbook, rule: str, roles: tuple[str, ...]) -> SelectedRows:
    return capacity_rows(carrier, rule, roles)


@clause(
    "N14:3",
    formats=STANDARD_TABLE_FORMATS,
    read=CAPACITY_REPORT,
    obligations=RowSummary("蔚来", CAPACITY_ANCHOR, RISK, CONCLUSION, RISK_PHRASES, FOLLOW_UP, NonEmptyExpect(blank_tokens=CAPACITY_BLANK), always_follow_up=True),
)
def risk_matches_conclusion(carrier: CarrierWorkbook, rule: str, roles: tuple[str, ...]) -> SelectedRows:
    return capacity_rows(carrier, rule, roles)


@clause("N14:4", formats=STANDARD_TABLE_FORMATS, read=CAPACITY_REPORT, obligations=RowCalculation("蔚来", CAPACITY_ANCHOR, YIELD, unread_pdf_numbers=True))
def yield_is_qualified_over_output(carrier: CarrierWorkbook, rule: str, roles: tuple[str, ...]) -> SelectedRows:
    return capacity_rows(carrier, rule, roles)


@clause("N14:5", formats=STANDARD_TABLE_FORMATS, read=CAPACITY_REPORT, obligations=RowCalculation("蔚来", CAPACITY_ANCHOR, JPH, unread_pdf_numbers=True))
def jph_is_output_over_time_and_lines(carrier: CarrierWorkbook, rule: str, roles: tuple[str, ...]) -> SelectedRows:
    return capacity_rows(carrier, rule, roles)


@clause("N14:6", formats=STANDARD_TABLE_FORMATS, read=CAPACITY_REPORT, obligations=RowCalculation("蔚来", CAPACITY_ANCHOR, MONTHLY, unread_pdf_numbers=True))
def monthly_capacity_is_product(carrier: CarrierWorkbook, rule: str, roles: tuple[str, ...]) -> SelectedRows:
    return capacity_rows(carrier, rule, roles)
