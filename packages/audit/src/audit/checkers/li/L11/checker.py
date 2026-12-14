from audit.checker_lib.li.proof_shard_c import (
    DEFAULT_BLANK,
    FLOW,
    FLOW_FIELDS,
    FLOW_GZ,
    FLOW_GZX,
    FLOW_TYPES,
)
from audit.checker_lib.report_headers import required
from audit.clauses import clause
from audit.proofs import EachRow, InSetExpect, LineItems, NonEmptyExpect, RowCondition, SheetDomain, StepMarks, StructuralPrerequisite
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS

_WRITTEN = NonEmptyExpect(blank_tokens=DEFAULT_BLANK)


_STRUCTURE = StructuralPrerequisite(
    sheet_clause_id="L11:2",
    sheet_point_id=FLOW.get_type_name(),
    table_clause_id="L11:2",
    table_columns=("工序名称", "产品特殊特性", "过程特殊特性"),
    table_point_id="明细表表头",
    rows_clause_id="L11:2",
    rows_point_id="工序名称",
)


@clause("L11:1", formats=STANDARD_TABLE_FORMATS, obligations=required("理想", tuple((name for name in FLOW_FIELDS if name != "修订日期")), DEFAULT_BLANK))
def clause_1() -> SheetDomain:
    return SheetDomain.PROCESS


@clause(
    "L11:2",
    formats=STANDARD_TABLE_FORMATS,
    obligations=EachRow("理想", "工序名称", ("产品特殊特性",), _WRITTEN, when=RowCondition(("产品特性类别",), InSetExpect(allowed=tuple(sorted(FLOW_GZ)), case_insensitive=True))),
)
def clause_2() -> SheetDomain:
    return SheetDomain.PROCESS


@clause(
    "L11:3",
    prerequisite=_STRUCTURE,
    formats=STANDARD_TABLE_FORMATS,
    obligations=EachRow(
        "理想", "工序名称", ("过程特殊特性",), LineItems("工序号", _WRITTEN), when=RowCondition(("过程特性类别",), InSetExpect(allowed=tuple(sorted(FLOW_GZX)), case_insensitive=True))
    ),
)
def clause_3() -> SheetDomain:
    return SheetDomain.PROCESS


@clause("L11:4", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=EachRow("理想", "工序名称", ("操作描述",), LineItems("工序号", _WRITTEN, count_names=True)))
def clause_4() -> SheetDomain:
    return SheetDomain.PROCESS


@clause("L11:5", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=StepMarks("理想", "工序名称", FLOW_TYPES, written_only=True))
def clause_5() -> SheetDomain:
    return SheetDomain.PROCESS


@clause("L11:6", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=StepMarks("理想", "工序名称", FLOW_TYPES, connected=True, written_only=True))
def clause_6() -> SheetDomain:
    return SheetDomain.PROCESS
