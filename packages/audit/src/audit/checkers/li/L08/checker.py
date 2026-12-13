"""Li control-plan stage, header, classifications and operation requirements."""

from functools import partial

from audit.checker_lib.li.proof_shard_c import CP, CP_FIELDS, CP_INLINE, NA_BLANK, SPECIAL_ALLOWED, STAGE, Proof, control_detail, control_headers, first_sheet, require_rows
from audit.clauses import clause
from audit.proofs import EachCriterion, FormFields, InSetExpect, NonEmptyExpect, ReadScope, RowPresence, SingleOption, WrittenValue
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, FormValue, SelectedFields, SelectedRows, open_carrier_workbook
from audit.tools.layout_extractors import DetailRow

_PLAN = partial(open_carrier_workbook, doc_type=CP)
_CLASS = "特殊特性分类"
_STAGE = "控制计划类型"
_WRITTEN = NonEmptyExpect(blank_tokens=NA_BLANK)
_HEADER = {name: WrittenValue((), NA_BLANK) if name in CP_INLINE else _WRITTEN for name in CP_FIELDS if name != _STAGE}
_SPECIAL = InSetExpect(allowed=tuple(x for x in SPECIAL_ALLOWED if x != "NA"), case_insensitive=True)


@clause("L08:1", formats=STANDARD_TABLE_FORMATS, read=_PLAN, obligations=FormFields("理想", {_STAGE: SingleOption(("生产",))}))
def clause_1(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, FormValue]:
    return control_headers(carrier, roles)


def _column(carrier: CarrierWorkbook, rule: str, role: str, *, operation_required: bool) -> SelectedFields:
    proof = Proof(carrier, rule)
    sheet = first_sheet(proof, CP)
    required = ("工序名称", role) if operation_required else (role,)
    table = control_detail(proof, sheet, required, anchor=("工序名称", role)) if sheet else None
    if not table or not require_rows(proof, table, "工序名称" if "工序名称" in table.headers else role):
        return SelectedFields((), tuple(proof.outcomes))
    entries = []
    for row in table.rows:
        if "工序名称" in table.headers and not proof.observe("工序名称", table.fact(row, "工序名称")):
            continue
        entries.append((f"{table.sheet.ws.title}!R{row}:{role}", carrier.translate_fact(table.fact(row, role))))
    return SelectedFields(tuple(entries), tuple(proof.outcomes))


@clause("L08:2", formats=STANDARD_TABLE_FORMATS, read=_PLAN, obligations=EachCriterion("理想", (_CLASS,), InSetExpect(allowed=SPECIAL_ALLOWED, compact_match=False)))
def clause_2(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return _column(carrier, rule, role, operation_required=False)


def _special_rows(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    proof = Proof(carrier, rule)
    sheet = first_sheet(proof, CP)
    table = control_detail(proof, sheet, columns, anchor=(_CLASS,)) if sheet else None
    if not table:
        return SelectedRows((), tuple(proof.outcomes))
    if not table.rows:
        return SelectedRows((), scope=ReadScope(total=0, checked=0, empty_basis="没有填写特殊特性分类的数据行", searched_sources=(table.area,)))
    rows = tuple((f"{table.sheet.ws.title}!R{r}", DetailRow(r, {field: carrier.translate_fact(table.fact(r, field)) for field in columns}, {})) for r in table.rows)
    return SelectedRows(rows, tuple(proof.outcomes))


@clause("L08:3", formats=STANDARD_TABLE_FORMATS, read=_PLAN, obligations=RowPresence("理想", ("产品", "过程"), when=(_CLASS, _WRITTEN), written=_WRITTEN))
def clause_3(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _special_rows(carrier, rule, columns)


@clause("L08:4", formats=STANDARD_TABLE_FORMATS, read=_PLAN, obligations=RowPresence("理想", ("控制方法",), when=(_CLASS, _SPECIAL), written=_WRITTEN))
def clause_4(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _special_rows(carrier, rule, columns)


@clause("L08:5", formats=STANDARD_TABLE_FORMATS, read=_PLAN, obligations=EachCriterion("理想", ("频率频次",), _WRITTEN))
def clause_5(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return _column(carrier, rule, role, operation_required=True)


@clause("L08:6", formats=STANDARD_TABLE_FORMATS, read=_PLAN, obligations=FormFields("理想", {_STAGE: SingleOption(tuple(STAGE)), **_HEADER}))
def clause_6(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, FormValue]:
    return control_headers(carrier, roles)
