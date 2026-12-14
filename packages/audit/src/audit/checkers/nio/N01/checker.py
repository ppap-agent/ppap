import re
from decimal import Decimal

from audit.checker_lib.nio.proof_shard_a import (
    COVER_FIELDS,
    MEASUREMENT_TARGETS,
)
from audit.clauses import clause
from audit.proofs import ColumnReferences, EachRow, FormFields, InSetExpect, MagnitudeLimit, NonEmptyExpect, RowCondition, RowMeasurements, SampleRequired, SheetDomain, StructuralPrerequisite
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from audit.tools.measurement_formula import MeasurementFormula

_KEY = "测点号"

_NA_DIRECTIONS = ("ND", "Gap", "Flush", "ND-", "Gap-", "Flush-")

_METRIC_DIRECTIONS = InSetExpect(allowed=("X", "Y", "Z", "ND"), case_insensitive=True)

_TOLERANCES = ("上公差", "下公差")

_LIMIT = MagnitudeLimit(maximum=Decimal("0.66"), warn_above=Decimal("0.33"), allowed_tokens=("", "NA", "N/A"))


_DETAIL_COLUMNS = (_KEY, "坐标X", "坐标Y", "坐标Z", *_TOLERANCES, "主要控制方向")

_STRUCTURE = StructuralPrerequisite(sheet_clause_id="N01:2", sheet_point_id="测量报告页", table_clause_id="N01:2", table_columns=_DETAIL_COLUMNS, rows_clause_id="N01:2", rows_point_id="测点号数据行")


@clause("N01:1", formats=STANDARD_TABLE_FORMATS, obligations=FormFields("蔚来", dict.fromkeys(COVER_FIELDS, NonEmptyExpect())))
def clause_1() -> SheetDomain:
    return SheetDomain.MEASUREMENTS


@clause("N01:2", formats=STANDARD_TABLE_FORMATS, obligations=EachRow("蔚来", _KEY, _DETAIL_COLUMNS[1:], NonEmptyExpect()))
def clause_2() -> SheetDomain:
    return SheetDomain.MEASUREMENTS


@clause(
    "N01:3",
    prerequisite=_STRUCTURE,
    formats=STANDARD_TABLE_FORMATS,
    obligations=EachRow(
        "蔚来", _KEY, _TOLERANCES, InSetExpect(allowed=("NA", "N/A"), case_insensitive=True), when=RowCondition(("主要控制方向",), InSetExpect(allowed=_NA_DIRECTIONS, case_insensitive=True))
    ),
)
def clause_3() -> SheetDomain:
    return SheetDomain.MEASUREMENTS


@clause(
    "N01:4", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=RowMeasurements("蔚来", SampleRequired(InSetExpect(allowed=("X", "Y", "Z", *_NA_DIRECTIONS), case_insensitive=True)))
)
def clause_4() -> SheetDomain:
    return SheetDomain.MEASUREMENTS


@clause(
    "N01:5",
    prerequisite=_STRUCTURE,
    formats=STANDARD_TABLE_FORMATS,
    obligations=EachRow("蔚来", _KEY, ("类型",), InSetExpect(allowed=("CC", "SC", "AC"), case_insensitive=True), when=RowCondition(("类型",), NonEmptyExpect())),
)
def clause_5() -> SheetDomain:
    return SheetDomain.MEASUREMENTS


@clause("N01:6", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=ColumnReferences("蔚来", _KEY, "测点图/截面", re.compile("[A-Za-z]{1,4}\\d{1,4}")))
def clause_6() -> SheetDomain:
    return SheetDomain.MEASUREMENTS


@clause("N01:7", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=RowMeasurements("蔚来", MeasurementFormula(kind="tolerance_interval"), target_sheets=MEASUREMENT_TARGETS))
def clause_7() -> SheetDomain:
    return SheetDomain.MEASUREMENTS


@clause(
    "N01:8",
    prerequisite=_STRUCTURE,
    formats=STANDARD_TABLE_FORMATS,
    obligations=RowMeasurements("蔚来", MeasurementFormula(kind="centering", tolerance=Decimal("0.02")), directions=_METRIC_DIRECTIONS),
)
def clause_8() -> SheetDomain:
    return SheetDomain.MEASUREMENTS


@clause("N01:9", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=EachRow("蔚来", _KEY, ("Centering",), _LIMIT))
def clause_9() -> SheetDomain:
    return SheetDomain.MEASUREMENTS


@clause(
    "N01:10",
    prerequisite=_STRUCTURE,
    formats=STANDARD_TABLE_FORMATS,
    obligations=RowMeasurements("蔚来", MeasurementFormula(kind="normalized_range", tolerance=Decimal("0.02")), directions=_METRIC_DIRECTIONS),
)
def clause_10() -> SheetDomain:
    return SheetDomain.MEASUREMENTS


@clause("N01:11", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=EachRow("蔚来", _KEY, ("Range",), _LIMIT))
def clause_11() -> SheetDomain:
    return SheetDomain.MEASUREMENTS
