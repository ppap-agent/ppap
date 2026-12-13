"""Li Auto L09 检具验收报告: the 检具清单 and 检具认可报告 are read from the original and each clause proves its verdict."""

from audit.checker_lib.fixture_report import fixture_proof
from audit.checker_lib.li.proof_shard_b import fixture_completeness, fixture_conclusion_link, fixture_list_sheets
from audit.checker_lib.report_headers import FIXTURE_REPORT, fixture_title, fixture_titles
from audit.clauses import SearchInput, clause
from audit.proofs import AttachmentConclusion, FixtureList
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, CellValues


@clause("L09:1", title="检具清单与检具认可报告完整", formats=STANDARD_TABLE_FORMATS, obligations=FixtureList("理想", 5, False))
def clause_1(query: SearchInput[FixtureList]):
    return fixture_proof(query, fixture_completeness)


@clause("L09:2", title="检具清单标题带车型代号前缀", formats=STANDARD_TABLE_FORMATS, read=FIXTURE_REPORT, obligations=fixture_title("理想"))
def clause_2(carrier: CarrierWorkbook, field: str) -> CellValues:
    return fixture_titles(carrier, tuple(fixture_list_sheets(carrier)), prefix_at_left=False)


@clause("L09:3", title="不合格项与结论的关联", formats=STANDARD_TABLE_FORMATS, obligations=AttachmentConclusion("理想", "adjacent"))
def clause_3(query: SearchInput[AttachmentConclusion]):
    return fixture_proof(query, fixture_conclusion_link)
