from audit.checker_lib.li.proof_shard_c import CP, CP_FIELDS, CP_INLINE, DEFAULT_BLANK, NA_BLANK, SPECIAL_ALLOWED, STAGE
from audit.clauses import clause
from audit.proofs import DetailRows, EachRow, FormFields, InSetExpect, NonEmptyExpect, RowPresence, SheetDomain, SingleOption, StructuralPrerequisite, WrittenValue
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS

_CLASS = "特殊特性分类"

_STAGE = "控制计划类型"

_WRITTEN = NonEmptyExpect(blank_tokens=NA_BLANK)

_HEADER = {name: WrittenValue((), NA_BLANK) if name in CP_INLINE else _WRITTEN for name in CP_FIELDS if name != _STAGE}

_SPECIAL = InSetExpect(allowed=tuple(x for x in SPECIAL_ALLOWED if x != "NA"), case_insensitive=True)

_OP = "工序名称"


def _domain(row: EachRow | RowPresence, *, fallback: str | None = None) -> DetailRows:
    return DetailRows(
        row,
        ("", *DEFAULT_BLANK),
        ("反应计划", "reaction plan", "备注"),
        stop_in="row",
        section_headers=True,
        nonempty="optional" if isinstance(row, RowPresence) else "sheet",
        fallback_key=fallback,
    )


_STRUCTURE = StructuralPrerequisite(sheet_clause_id="L08:2", sheet_point_id=CP.get_type_name(), table_clause_id="L08:2", table_columns=(_CLASS,), table_point_id="明细表表头")


@clause("L08:1", formats=STANDARD_TABLE_FORMATS, obligations=FormFields("理想", {_STAGE: SingleOption(("生产",))}))
def clause_1() -> SheetDomain:
    return SheetDomain.CONTROL


@clause("L08:2", formats=STANDARD_TABLE_FORMATS, obligations=_domain(EachRow("理想", _OP, (_CLASS,), InSetExpect(allowed=SPECIAL_ALLOWED, compact_match=False)), fallback=_CLASS))
def clause_2() -> SheetDomain:
    return SheetDomain.CONTROL


@clause("L08:3", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=_domain(RowPresence("理想", ("产品", "过程"), when=(_CLASS, _WRITTEN), written=_WRITTEN)))
def clause_3() -> SheetDomain:
    return SheetDomain.CONTROL


@clause("L08:4", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=_domain(RowPresence("理想", ("控制方法",), when=(_CLASS, _SPECIAL), written=_WRITTEN)))
def clause_4() -> SheetDomain:
    return SheetDomain.CONTROL


@clause("L08:5", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=_domain(EachRow("理想", _OP, ("频率频次",), _WRITTEN)))
def clause_5() -> SheetDomain:
    return SheetDomain.CONTROL


@clause("L08:6", formats=STANDARD_TABLE_FORMATS, obligations=FormFields("理想", {_STAGE: SingleOption(tuple(STAGE)), **_HEADER}))
def clause_6() -> SheetDomain:
    return SheetDomain.CONTROL
