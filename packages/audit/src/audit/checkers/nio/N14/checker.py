"""NIO N14 生产系统产能评估报告: each clause reads the capacity evaluation sheet and returns a proof over located cells."""

from audit.checker_lib.capacity import CONCLUSION, FOLLOW_UP, JPH, MONTHLY, RISK, RISK_PHRASES, YIELD
from audit.checker_lib.nio.proof_shard_d import CAPACITY_ALL_COLUMNS, CAPACITY_ANCHOR, CAPACITY_BLANK, LAYOUT
from audit.checker_lib.report_headers import CAPACITY_FIELDS
from audit.clauses import clause
from audit.proofs import EachRow, NonEmptyExpect, ReportHeader, RowCalculation, RowSummary, StructuralPrerequisite
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, KeyTableLayout

_SHEET_STRUCTURE = StructuralPrerequisite(sheet_clause_id="N14:1")
_STRUCTURE = StructuralPrerequisite(sheet_clause_id="N14:1", table_clause_id="N14:2", table_columns=CAPACITY_ALL_COLUMNS, rows_clause_id="N14:2")


@clause("N14:1", formats=STANDARD_TABLE_FORMATS, obligations=ReportHeader("蔚来", dict.fromkeys(CAPACITY_FIELDS, NonEmptyExpect(blank_tokens=CAPACITY_BLANK))))
def header_fields_filled() -> KeyTableLayout:
    return LAYOUT


@clause("N14:2", prerequisite=_SHEET_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=EachRow("蔚来", CAPACITY_ANCHOR, CAPACITY_ALL_COLUMNS[1:], NonEmptyExpect(blank_tokens=CAPACITY_BLANK)))
def capacity_rows_filled() -> KeyTableLayout:
    return LAYOUT


@clause(
    "N14:3",
    prerequisite=_STRUCTURE,
    formats=STANDARD_TABLE_FORMATS,
    obligations=RowSummary("蔚来", CAPACITY_ANCHOR, RISK, CONCLUSION, RISK_PHRASES, FOLLOW_UP, NonEmptyExpect(blank_tokens=CAPACITY_BLANK), always_follow_up=True),
)
def risk_matches_conclusion() -> KeyTableLayout:
    return LAYOUT


@clause("N14:4", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=RowCalculation("蔚来", CAPACITY_ANCHOR, YIELD, unread_pdf_numbers=True))
def yield_is_qualified_over_output() -> KeyTableLayout:
    return LAYOUT


@clause("N14:5", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=RowCalculation("蔚来", CAPACITY_ANCHOR, JPH, unread_pdf_numbers=True))
def jph_is_output_over_time_and_lines() -> KeyTableLayout:
    return LAYOUT


@clause("N14:6", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=RowCalculation("蔚来", CAPACITY_ANCHOR, MONTHLY, unread_pdf_numbers=True))
def monthly_capacity_is_product() -> KeyTableLayout:
    return LAYOUT
