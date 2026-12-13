"""Li Auto L10 模具验收报告: the header fields, the process-type rows and the pictures are read from the original and each clause proves its verdict."""

from functools import partial
from typing import Any

from audit.checker_lib.li.proof_shard_b import (
    TOOLING_FIELDS,
    TOOLING_REQUIRED_FILLED,
    tooling_confirmations,
    tooling_header_fields,
    tooling_items,
    tooling_photos,
    tooling_signatures,
)
from audit.checker_lib.report_headers import required
from audit.checker_lib.tooling import TOOLING_CONFIRM, mold_dimensions, signatures
from audit.clauses import clause
from audit.kinds import PpapDocumentType
from audit.proofs import EachCriterion, EachRow, FormFields, NonEmptyExpect, PictureColumn
from audit.tools.audit_ir import RawFact
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, FormValue, SelectedFields, SelectedRows, open_carrier_workbook

_TABLE = partial(open_carrier_workbook, doc_type=PpapDocumentType.TOOLING_APPROVAL_REPORT)


@clause("L10:1", title="零件供应商名称与提交日期", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=required("理想", tuple(TOOLING_FIELDS)))
def clause_1(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return tooling_header_fields(carrier, roles)


@clause("L10:2", title="工艺类型及相关字段", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("理想", "工艺类型", TOOLING_REQUIRED_FILLED, NonEmptyExpect()))
def clause_2(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return tooling_items(carrier, rule, columns)


@clause("L10:3", title="模具设计尺寸格式", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=mold_dimensions("理想"))
def clause_3(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return tooling_items(carrier, rule, columns)


@clause("L10:4", title="实物照片", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=FormFields("理想", {"实物照片": PictureColumn("all")}))
def clause_4(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, FormValue]:
    return tooling_photos(carrier, roles)


@clause("L10:5", title="编制和审核字段", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=signatures("理想", picture_alone=True))
def clause_5(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, FormValue]:
    return tooling_signatures(carrier, roles)


@clause(
    "L10:6",
    title="实物确认",
    formats=STANDARD_TABLE_FORMATS,
    read=_TABLE,
    obligations=EachCriterion("理想", ("实物确认",), TOOLING_CONFIRM),
)
def clause_6(carrier: CarrierWorkbook, rule: str, field: str) -> SelectedFields:
    return tooling_confirmations(carrier, rule, field)
