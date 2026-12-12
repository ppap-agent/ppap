"""Li Auto L10 模具验收报告: the header fields, the process-type rows and the pictures are read from the original and each clause proves its verdict."""

from functools import partial

from audit.checker_lib.li.proof_shard_b import (
    tooling_confirmations,
    tooling_dimensions,
    tooling_header_fields,
    tooling_photos,
    tooling_process_fields,
    tooling_signatures,
)
from audit.checker_lib.tooling import TOOLING_CONFIRM
from audit.clauses import clause
from audit.contracts import GroupContextInput
from audit.kinds import PpapDocumentType
from audit.proofs import EachCriterion
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedFields, open_carrier_workbook
from documents.original import Original


@clause("L10:1", title="零件供应商名称与提交日期", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput):
    return tooling_header_fields(doc, batch)


@clause("L10:2", title="工艺类型及相关字段", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput):
    return tooling_process_fields(doc, batch)


@clause("L10:3", title="模具设计尺寸格式", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput):
    return tooling_dimensions(doc, batch)


@clause("L10:4", title="实物照片", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput):
    return tooling_photos(doc, batch)


@clause("L10:5", title="编制和审核字段", formats=STANDARD_TABLE_FORMATS)
def clause_5(doc: Original, batch: GroupContextInput):
    return tooling_signatures(doc, batch)


@clause(
    "L10:6",
    title="实物确认",
    formats=STANDARD_TABLE_FORMATS,
    read=partial(open_carrier_workbook, doc_type=PpapDocumentType.TOOLING_APPROVAL_REPORT),
    obligations=EachCriterion("理想", ("实物确认",), TOOLING_CONFIRM),
)
def clause_6(carrier: CarrierWorkbook, rule: str, field: str) -> SelectedFields:
    return tooling_confirmations(carrier, rule, field)
