from audit.checker_lib.li.proof_shard_c import (
    DEFAULT_BLANK,
    SPECIAL,
    SPECIAL_COLUMNS_REQUIRED,
    SPECIAL_FIELDS,
    SPECIAL_PARENT,
    SPECIAL_PREVENTION,
    SPECIAL_RISK,
    SPECIAL_STEP,
)
from audit.checker_lib.report_headers import required
from audit.clauses import clause
from audit.proofs import EachRow, InSetExpect, NonEmptyExpect, RowCondition, SheetDomain, StructuralPrerequisite
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS

_WRITTEN = NonEmptyExpect(blank_tokens=DEFAULT_BLANK)

_DETAILS = tuple(name for name in SPECIAL_COLUMNS_REQUIRED if name not in (SPECIAL_STEP, SPECIAL_PARENT))

_HIGH = InSetExpect(allowed=("高风险",))


_STRUCTURE = StructuralPrerequisite(
    sheet_clause_id="L12:2", sheet_point_id=SPECIAL.get_type_name(), table_clause_id="L12:2", table_columns=(SPECIAL_STEP, *_DETAILS, SPECIAL_PARENT), table_point_id="明细表表头"
)


@clause("L12:1", formats=STANDARD_TABLE_FORMATS, obligations=required("理想", tuple(SPECIAL_FIELDS), DEFAULT_BLANK))
def clause_1() -> SheetDomain:
    return SheetDomain.FEATURES


@clause("L12:2", formats=STANDARD_TABLE_FORMATS, obligations=EachRow("理想", SPECIAL_STEP, _DETAILS, _WRITTEN))
def clause_2() -> SheetDomain:
    return SheetDomain.FEATURES


@clause(
    "L12:3", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=EachRow("理想", SPECIAL_RISK, (SPECIAL_STEP, SPECIAL_PREVENTION), _WRITTEN, when=RowCondition((SPECIAL_RISK,), _HIGH))
)
def clause_3() -> SheetDomain:
    return SheetDomain.FEATURES
