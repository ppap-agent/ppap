from audit.checker_lib.report_headers import fixture_title
from audit.clauses import clause
from audit.proofs import AttachmentConclusion, FixtureList, SheetDomain
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS


@clause("N11:1", title="检具清单与认可报告完整性审核", formats=STANDARD_TABLE_FORMATS, obligations=FixtureList("蔚来", None, True))
def clause_1() -> None:
    return None


@clause("N11:2", title="检具清单标题规范性审核", formats=STANDARD_TABLE_FORMATS, obligations=fixture_title("蔚来"))
def clause_2() -> SheetDomain:
    return SheetDomain.FIXTURES


@clause("N11:3", title="所附文件与结论一致性审核", formats=STANDARD_TABLE_FORMATS, obligations=AttachmentConclusion("蔚来", "same_cell"))
def clause_3() -> None:
    return None
