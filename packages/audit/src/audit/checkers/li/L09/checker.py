from audit.checker_lib.report_headers import fixture_title
from audit.clauses import clause
from audit.proofs import AttachmentConclusion, FixtureList, SheetDomain
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS


@clause("L09:1", title="检具清单与检具认可报告完整", formats=STANDARD_TABLE_FORMATS, obligations=FixtureList("理想", 5, False))
def clause_1() -> None:
    return None


@clause("L09:2", title="检具清单标题带车型代号前缀", formats=STANDARD_TABLE_FORMATS, obligations=fixture_title("理想"))
def clause_2() -> SheetDomain:
    return SheetDomain.FIXTURES


@clause("L09:3", title="不合格项与结论的关联", formats=STANDARD_TABLE_FORMATS, obligations=AttachmentConclusion("理想", "adjacent"))
def clause_3() -> None:
    return None
