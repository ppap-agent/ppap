"""Li Auto L14 生产系统产能评估报告: each clause is a declared check proved over the carrier workbook."""

from dataclasses import replace

from audit.checker_lib.capacity import CONCLUSION, FOLLOW_UP, JPH, MONTHLY, RISK, RISK_PHRASES, YIELD
from audit.checker_lib.li.proof_shard_d import CAPACITY_LINE, CAPACITY_ROW_COLUMNS, LAYOUT
from audit.checker_lib.report_headers import CAPACITY_FIELDS
from audit.clauses import clause
from audit.proofs import EachRow, NonEmptyExpect, ReportHeader, RowCalculation, RowSummary, StructuralPrerequisite
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, KeyTableLayout

_SHEET_STRUCTURE = StructuralPrerequisite(sheet_clause_id="L14:1")
_STRUCTURE = StructuralPrerequisite(sheet_clause_id="L14:1", table_clause_id="L14:2", table_columns=CAPACITY_ROW_COLUMNS, rows_clause_id="L14:2")


@clause("L14:1", formats=STANDARD_TABLE_FORMATS, obligations=ReportHeader("理想", dict.fromkeys(CAPACITY_FIELDS, NonEmptyExpect())))
def clause_1() -> KeyTableLayout:
    return LAYOUT


@clause("L14:2", prerequisite=_SHEET_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=EachRow("理想", CAPACITY_LINE, CAPACITY_ROW_COLUMNS[1:], NonEmptyExpect()))
def clause_2() -> KeyTableLayout:
    return LAYOUT


@clause("L14:3", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=RowSummary("理想", None, RISK, CONCLUSION, RISK_PHRASES, FOLLOW_UP, NonEmptyExpect(), always_follow_up=False))
def clause_3() -> KeyTableLayout:
    return LAYOUT


@clause("L14:4", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=RowCalculation("理想", CAPACITY_LINE, YIELD, percentages=("良率",), pdf_rounding=True, grouped_numbers=True))
def clause_4() -> KeyTableLayout:
    return LAYOUT


@clause("L14:5", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=RowCalculation("理想", CAPACITY_LINE, JPH, percentages=(), pdf_rounding=True, grouped_numbers=True))
def clause_5() -> KeyTableLayout:
    return LAYOUT


@clause(
    "L14:6",
    prerequisite=_STRUCTURE,
    formats=STANDARD_TABLE_FORMATS,
    obligations=RowCalculation(
        "理想", CAPACITY_LINE, replace(MONTHLY, displayed_factors=(JPH.result, "累积良率"), cross_check=JPH), percentages=("累积良率",), pdf_rounding=True, grouped_numbers=True
    ),
)
def clause_6() -> KeyTableLayout:
    return LAYOUT
