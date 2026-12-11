"""Li Auto L09 检具验收报告: the 检具清单 and 检具认可报告 are read from the original and each clause proves its verdict."""

from audit.checker_lib.li.proof_shard_b import fixture_completeness, fixture_conclusion_link, fixture_prefix
from audit.clauses import clause
from audit.contracts import GroupContextInput
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from documents.original import Original


@clause("L09:1", title="检具清单与检具认可报告完整", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput):
    return fixture_completeness(doc, batch)


@clause("L09:2", title="检具清单标题带车型代号前缀", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput):
    return fixture_prefix(doc, batch)


@clause("L09:3", title="不合格项与结论的关联", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput):
    return fixture_conclusion_link(doc, batch)
