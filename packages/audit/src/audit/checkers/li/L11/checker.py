"""Process flow diagram checks for identity, step details and continuity."""

from functools import partial
from typing import Any

from audit.checker_lib.li.proof_shard_c import (
    DEFAULT_BLANK,
    FLOW,
    FLOW_FIELDS,
    FLOW_GZ,
    FLOW_GZX,
    FLOW_TYPES,
    flow_content,
    flow_definitions,
    process_headers,
)
from audit.checker_lib.report_headers import required
from audit.clauses import clause
from audit.proofs import EachRow, InSetExpect, LineItems, NonEmptyExpect, RowCondition, StepMarks
from audit.tools.audit_ir import RawFact
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedRows, SelectedSteps, open_carrier_workbook

_TABLE = partial(open_carrier_workbook, doc_type=FLOW)


@clause("L11:1", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=required("理想", tuple(name for name in FLOW_FIELDS if name != "修订日期"), DEFAULT_BLANK))
def clause_1(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return process_headers(carrier, roles, FLOW)


_WRITTEN = NonEmptyExpect(blank_tokens=DEFAULT_BLANK)


@clause(
    "L11:2",
    formats=STANDARD_TABLE_FORMATS,
    read=_TABLE,
    obligations=EachRow("理想", "工序名称", ("产品特殊特性",), _WRITTEN, when=RowCondition(("产品特性类别",), InSetExpect(allowed=tuple(sorted(FLOW_GZ)), case_insensitive=True))),
)
def clause_2(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return flow_content(carrier, rule, columns)


@clause(
    "L11:3",
    formats=STANDARD_TABLE_FORMATS,
    read=_TABLE,
    obligations=EachRow(
        "理想", "工序名称", ("过程特殊特性",), LineItems("工序号", _WRITTEN), when=RowCondition(("过程特性类别",), InSetExpect(allowed=tuple(sorted(FLOW_GZX)), case_insensitive=True))
    ),
)
def clause_3(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return flow_content(carrier, rule, columns)


@clause("L11:4", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("理想", "工序名称", ("操作描述",), LineItems("工序号", _WRITTEN, count_names=True)))
def clause_4(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return flow_content(carrier, rule, columns)


@clause("L11:5", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=StepMarks("理想", "工序名称", FLOW_TYPES, written_only=True))
def clause_5(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedSteps:
    return flow_definitions(carrier, rule, columns, connections=False)


@clause("L11:6", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=StepMarks("理想", "工序名称", FLOW_TYPES, connected=True, written_only=True))
def clause_6(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedSteps:
    return flow_definitions(carrier, rule, columns, connections=True)
