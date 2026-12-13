"""NIO N12 模具验收报告: each clause reads the original and returns a proof of its verdict."""

from functools import partial
from typing import Any

from audit.checker_lib.nio.proof_shard_b import TOOLING_FIELDS, TOOLING_FILLED, tooling_confirmations, tooling_header_fields, tooling_items, tooling_photos, tooling_signatures
from audit.checker_lib.report_headers import required
from audit.checker_lib.tooling import TOOLING_CONFIRM, mold_dimensions, signatures
from audit.clauses import clause
from audit.kinds import PpapDocumentType
from audit.proofs import EachCriterion, EachRow, FormFields, NonEmptyExpect, PictureColumn
from audit.tools.audit_ir import RawFact
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, FormValue, SelectedFields, SelectedRows, open_carrier_workbook

_TABLE = partial(open_carrier_workbook, doc_type=PpapDocumentType.TOOLING_APPROVAL_REPORT)


@clause("N12:1", title="零件供应商名称与提交日期字段检查", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=required("蔚来", tuple(TOOLING_FIELDS)))
def clause_1(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return tooling_header_fields(carrier, roles)


@clause("N12:2", title="关键列完整性与内容非空检查", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("蔚来", "工艺类型", TOOLING_FILLED, NonEmptyExpect()))
def clause_2(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return tooling_items(carrier, rule, columns)


@clause("N12:3", title="模具设计尺寸格式检查", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=mold_dimensions("蔚来"))
def clause_3(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return tooling_items(carrier, rule, columns)


@clause("N12:4", title="实物照片列检查", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=FormFields("蔚来", {"实物照片": PictureColumn("any")}))
def clause_4(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, FormValue]:
    return tooling_photos(carrier, roles)


@clause("N12:5", title="编制与审核字段检查", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=signatures("蔚来", picture_alone=False))
def clause_5(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, FormValue]:
    return tooling_signatures(carrier, roles)


@clause(
    "N12:6",
    title="实物确认列内容检查",
    formats=STANDARD_TABLE_FORMATS,
    read=_TABLE,
    obligations=EachCriterion("蔚来", ("实物确认",), TOOLING_CONFIRM),
)
def clause_6(carrier: CarrierWorkbook, rule: str, field: str) -> SelectedFields:
    return tooling_confirmations(carrier, rule, field)
