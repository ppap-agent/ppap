"""NIO N07 零部件设计验证报告（DV报告_PV报告_试验报告）: each clause reads the original and returns a proof of its verdict."""

from functools import partial

from audit.checker_lib.nio.proof_shard_b import DPVR_PASS_CONCLUSIONS, DPVR_SPEC, DPVR_TEST_TYPES, n07_1, n07_4, n07_5, n07_6, selected_test_rows
from audit.clauses import clause, clause_rule_text
from audit.contracts import GroupContextInput
from audit.kinds import PpapDocumentType
from audit.proofs import EachRow
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedRows, open_carrier_workbook
from documents.original import Original

_TABLE = partial(open_carrier_workbook, doc_type=PpapDocumentType.DPVR)


@clause("N07:1", title="文件编号审核", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput):
    rule_text = clause_rule_text(doc, batch, customer="蔚来", clause_id="N07:1")
    return n07_1(doc, rule_text)


@clause("N07:2", title="试验结论审核", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("蔚来", "序号", ("实际试验结果",), DPVR_PASS_CONCLUSIONS))
def clause_2(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return selected_test_rows(carrier, rule, columns, DPVR_SPEC, "N07:2")


@clause("N07:3", title="试验类型审核", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("蔚来", "序号", ("试验类型",), DPVR_TEST_TYPES))
def clause_3(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return selected_test_rows(carrier, rule, columns, DPVR_SPEC, "N07:3")


@clause("N07:4", title="印章审核", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput):
    rule_text = clause_rule_text(doc, batch, customer="蔚来", clause_id="N07:4")
    return n07_4(doc, rule_text)


@clause("N07:5", title="试验图片审核", formats=STANDARD_TABLE_FORMATS)
def clause_5(doc: Original, batch: GroupContextInput):
    rule_text = clause_rule_text(doc, batch, customer="蔚来", clause_id="N07:5")
    return n07_5(doc, rule_text)


@clause("N07:6", title="样品数量审核", formats=STANDARD_TABLE_FORMATS)
def clause_6(doc: Original, batch: GroupContextInput):
    rule_text = clause_rule_text(doc, batch, customer="蔚来", clause_id="N07:6")
    return n07_6(doc, rule_text)
