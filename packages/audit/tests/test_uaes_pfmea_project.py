"""Whether a PFMEA cell cites lessons learned: the word alone is not a citation, a named source is."""

import json

import pytest
from audit.checker_lib.uaes.fmea import Rows


@pytest.mark.parametrize(
    ("text", "cited"),
    [("经验教训：参考F01R10Y776 8D报告", True), ("Lessons learned: 2023 customer complaint #A12", True), ("经验教训 Lessons Learned", False)],
)
def test_the_clause_word_itself_cites_lessons_learned_when_it_names_a_source(text, cited):
    assert (Rows.lesson(text) is not None) is cited


@pytest.mark.parametrize(
    ("citation", "status"),
    [("经验教训：参考 TS-95 工单中的压接开裂投诉", "PASS"), ("经验教训：参考以往经验", "UNABLE"), ("技术资料附件", "NG")],
)
def test_a_revision_record_does_not_replace_the_concrete_citation(tmp_path, citation, status):
    from audit.checkers.uaes.U07.checker import require_citation_and_record
    from openpyxl import Workbook

    path = tmp_path / "unfamiliar-layout.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "修订记事"
    sheet["C8"] = citation
    for col, (header, value) in enumerate(zip(("版本号", "修改日期", "修改内容", "修改人"), ("B", "2026-03-11", "更新工序", "王工")), start=2):
        sheet.cell(12, col, header)
        sheet.cell(13, col, value)
    book.save(path)
    book.close()
    result = require_citation_and_record(path)
    assert result.status == status, result.suggestions
    assert any(json.loads(s.locator).get("cell") == "D13" and s.excerpt == "更新工序" for s in result.evidence.sources)
