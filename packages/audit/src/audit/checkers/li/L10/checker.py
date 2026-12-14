from audit.checker_lib.li.proof_shard_b import (
    TOOLING_FIELDS,
    TOOLING_REQUIRED_FILLED,
)
from audit.checker_lib.report_headers import required
from audit.checker_lib.tooling import TOOLING_CONFIRM, mold_dimensions, signatures
from audit.clauses import clause
from audit.proofs import EachCriterion, EachRow, FormFields, NonEmptyExpect, PictureColumn, SheetDomain, StructuralPrerequisite
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS

_STRUCTURE = StructuralPrerequisite(sheet_clause_id="L10:2", sheet_point_id="sheet:missing", table_clause_id="L10:2", table_columns=("工艺类型", *TOOLING_REQUIRED_FILLED))


@clause("L10:1", title="零件供应商名称与提交日期", formats=STANDARD_TABLE_FORMATS, obligations=required("理想", tuple(TOOLING_FIELDS)))
def clause_1() -> SheetDomain:
    return SheetDomain.TOOLING


@clause("L10:2", title="工艺类型及相关字段", formats=STANDARD_TABLE_FORMATS, obligations=EachRow("理想", "工艺类型", TOOLING_REQUIRED_FILLED, NonEmptyExpect()))
def clause_2() -> SheetDomain:
    return SheetDomain.TOOLING


@clause("L10:3", prerequisite=_STRUCTURE, title="模具设计尺寸格式", formats=STANDARD_TABLE_FORMATS, obligations=mold_dimensions("理想"))
def clause_3() -> SheetDomain:
    return SheetDomain.TOOLING


@clause("L10:4", title="实物照片", formats=STANDARD_TABLE_FORMATS, obligations=FormFields("理想", {"实物照片": PictureColumn("all")}))
def clause_4() -> SheetDomain:
    return SheetDomain.TOOLING


@clause("L10:5", title="编制和审核字段", formats=STANDARD_TABLE_FORMATS, obligations=signatures("理想", picture_alone=True))
def clause_5() -> SheetDomain:
    return SheetDomain.TOOLING


@clause("L10:6", prerequisite=_STRUCTURE, title="实物确认", formats=STANDARD_TABLE_FORMATS, obligations=EachCriterion("理想", ("实物确认",), TOOLING_CONFIRM))
def clause_6() -> SheetDomain:
    return SheetDomain.TOOLING
