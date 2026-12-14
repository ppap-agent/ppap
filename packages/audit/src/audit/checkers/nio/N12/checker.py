from audit.checker_lib.nio.proof_shard_b import TOOLING_FIELDS, TOOLING_FILLED, TOOLING_REQUIRED
from audit.checker_lib.report_headers import required
from audit.checker_lib.tooling import TOOLING_CONFIRM, mold_dimensions, signatures
from audit.clauses import clause
from audit.proofs import EachCriterion, EachRow, FormFields, NonEmptyExpect, PictureColumn, SheetDomain, StructuralPrerequisite
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS

_STRUCTURE = StructuralPrerequisite(sheet_clause_id="N12:2", sheet_point_id="sheet", table_clause_id="N12:2", table_columns=TOOLING_REQUIRED)


@clause("N12:1", title="零件供应商名称与提交日期字段检查", formats=STANDARD_TABLE_FORMATS, obligations=required("蔚来", tuple(TOOLING_FIELDS)))
def clause_1() -> SheetDomain:
    return SheetDomain.TOOLING


@clause("N12:2", title="关键列完整性与内容非空检查", formats=STANDARD_TABLE_FORMATS, obligations=EachRow("蔚来", "工艺类型", TOOLING_FILLED, NonEmptyExpect()))
def clause_2() -> SheetDomain:
    return SheetDomain.TOOLING


@clause("N12:3", prerequisite=_STRUCTURE, title="模具设计尺寸格式检查", formats=STANDARD_TABLE_FORMATS, obligations=mold_dimensions("蔚来"))
def clause_3() -> SheetDomain:
    return SheetDomain.TOOLING


@clause("N12:4", title="实物照片列检查", formats=STANDARD_TABLE_FORMATS, obligations=FormFields("蔚来", {"实物照片": PictureColumn("any")}))
def clause_4() -> SheetDomain:
    return SheetDomain.TOOLING


@clause("N12:5", title="编制与审核字段检查", formats=STANDARD_TABLE_FORMATS, obligations=signatures("蔚来", picture_alone=False))
def clause_5() -> SheetDomain:
    return SheetDomain.TOOLING


@clause("N12:6", prerequisite=_STRUCTURE, title="实物确认列内容检查", formats=STANDARD_TABLE_FORMATS, obligations=EachCriterion("蔚来", ("实物确认",), TOOLING_CONFIRM))
def clause_6() -> SheetDomain:
    return SheetDomain.TOOLING
