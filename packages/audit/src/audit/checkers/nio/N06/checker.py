"""NIO N06 零部件设计验证计划和报告（DVP&R）: each clause reads the original and returns a proof of its verdict."""

from audit.checker_lib.nio.proof_shard_b import DVPR_HARD_TOOLING, DVPR_VALID_RESULTS, n06_1, n06_2, n06_3, n06_4, n06_5, n06_6, n06_7
from audit.clauses import clause, clause_rule_text
from audit.contracts import GroupContextInput
from audit.proofs import ConditionalCriterion
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from documents.original import Original


@clause("N06:1", title="基础信息字段完整性审核", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput):
    rule_text = clause_rule_text(doc, batch, customer="蔚来", clause_id="N06:1")
    return n06_1(doc, rule_text)


@clause("N06:2", title="试验计划列完整性审核", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput):
    rule_text = clause_rule_text(doc, batch, customer="蔚来", clause_id="N06:2")
    return n06_2(doc, rule_text)


@clause("N06:3", title="PV试验样本状态一致性审核", formats=STANDARD_TABLE_FORMATS, field_criteria={"状态": ConditionalCriterion(DVPR_HARD_TOOLING)})
def clause_3(doc: Original, batch: GroupContextInput):
    rule_text = clause_rule_text(doc, batch, customer="蔚来", clause_id="N06:3")
    return n06_3(doc, rule_text)


@clause("N06:4", title="计划时间逻辑审核", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput):
    rule_text = clause_rule_text(doc, batch, customer="蔚来", clause_id="N06:4")
    return n06_4(doc, rule_text)


@clause("N06:5", title="实际试验时间逻辑审核", formats=STANDARD_TABLE_FORMATS)
def clause_5(doc: Original, batch: GroupContextInput):
    rule_text = clause_rule_text(doc, batch, customer="蔚来", clause_id="N06:5")
    return n06_5(doc, rule_text)


@clause("N06:6", title="试验结果有效性审核", formats=STANDARD_TABLE_FORMATS, field_criteria={"实际试验结果": DVPR_VALID_RESULTS})
def clause_6(doc: Original, batch: GroupContextInput):
    rule_text = clause_rule_text(doc, batch, customer="蔚来", clause_id="N06:6")
    return n06_6(doc, rule_text)


@clause("N06:7", title="试验报告编号完整性审核", formats=STANDARD_TABLE_FORMATS)
def clause_7(doc: Original, batch: GroupContextInput):
    rule_text = clause_rule_text(doc, batch, customer="蔚来", clause_id="N06:7")
    return n06_7(doc, rule_text)
