"""NIO N12 模具验收报告: each clause reads the original and returns a proof of its verdict."""

from functools import partial

from audit.checker_lib.nio.proof_shard_b import n12_1, n12_2, n12_3, n12_4, n12_5, tooling_confirmations
from audit.checker_lib.tooling import TOOLING_CONFIRM
from audit.clauses import clause, clause_rule_text
from audit.contracts import GroupContextInput
from audit.kinds import PpapDocumentType
from audit.proofs import EachCriterion
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedFields, open_carrier_workbook
from documents.original import Original


@clause("N12:1", title="零件供应商名称与提交日期字段检查", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput):
    rule_text = clause_rule_text(doc, batch, customer="蔚来", clause_id="N12:1")
    return n12_1(doc, rule_text)


@clause("N12:2", title="关键列完整性与内容非空检查", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput):
    rule_text = clause_rule_text(doc, batch, customer="蔚来", clause_id="N12:2")
    return n12_2(doc, rule_text)


@clause("N12:3", title="模具设计尺寸格式检查", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput):
    rule_text = clause_rule_text(doc, batch, customer="蔚来", clause_id="N12:3")
    return n12_3(doc, rule_text)


@clause("N12:4", title="实物照片列检查", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput):
    rule_text = clause_rule_text(doc, batch, customer="蔚来", clause_id="N12:4")
    return n12_4(doc, rule_text)


@clause("N12:5", title="编制与审核字段检查", formats=STANDARD_TABLE_FORMATS)
def clause_5(doc: Original, batch: GroupContextInput):
    rule_text = clause_rule_text(doc, batch, customer="蔚来", clause_id="N12:5")
    return n12_5(doc, rule_text)


@clause(
    "N12:6",
    title="实物确认列内容检查",
    formats=STANDARD_TABLE_FORMATS,
    read=partial(open_carrier_workbook, doc_type=PpapDocumentType.TOOLING_APPROVAL_REPORT),
    obligations=EachCriterion("蔚来", ("实物确认",), TOOLING_CONFIRM),
)
def clause_6(carrier: CarrierWorkbook, rule: str, field: str) -> SelectedFields:
    return tooling_confirmations(carrier, rule, field)
