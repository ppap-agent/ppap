"""NIO N11 检具验收报告: each clause reads the original and returns a proof of its verdict."""

from audit.checker_lib.nio.proof_shard_b import CLAUSE_TEXT, n11_1, n11_2, n11_3
from audit.clauses import clause, clause_rule_text
from audit.contracts import GroupContextInput
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from documents.original import Original


@clause("N11:1", title="检具清单与认可报告完整性审核", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput):
    rule_text = clause_rule_text(doc, batch, default=CLAUSE_TEXT["N11:1"])
    return n11_1(doc, batch, rule_text)


@clause("N11:2", title="检具清单标题规范性审核", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput):
    rule_text = clause_rule_text(doc, batch, default=CLAUSE_TEXT["N11:2"])
    return n11_2(doc, rule_text)


@clause("N11:3", title="所附文件与结论一致性审核", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput):
    rule_text = clause_rule_text(doc, batch, default=CLAUSE_TEXT["N11:3"])
    return n11_3(doc, batch, rule_text)
