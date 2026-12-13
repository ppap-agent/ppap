"""NIO N11 检具验收报告: each clause reads the original and returns a proof of its verdict."""

from audit.checker_lib.fixture_report import fixture_proof
from audit.checker_lib.nio.proof_shard_b import fixture_sheets, n11_1, n11_3
from audit.checker_lib.report_headers import FIXTURE_REPORT, fixture_title, fixture_titles
from audit.clauses import SearchInput, clause
from audit.proofs import AttachmentConclusion, FixtureList
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, CellValues


@clause("N11:1", title="检具清单与认可报告完整性审核", formats=STANDARD_TABLE_FORMATS, obligations=FixtureList("蔚来", None, True))
def clause_1(query: SearchInput[FixtureList]):
    return fixture_proof(query, n11_1)


@clause("N11:2", title="检具清单标题规范性审核", formats=STANDARD_TABLE_FORMATS, read=FIXTURE_REPORT, obligations=fixture_title("蔚来"))
def clause_2(carrier: CarrierWorkbook, field: str) -> CellValues:
    return fixture_titles(carrier, fixture_sheets(carrier).lists, prefix_at_left=True)


@clause("N11:3", title="所附文件与结论一致性审核", formats=STANDARD_TABLE_FORMATS, obligations=AttachmentConclusion("蔚来", "same_cell"))
def clause_3(query: SearchInput[AttachmentConclusion]):
    return fixture_proof(query, n11_3)
