"""Whether a PFMEA cell cites lessons learned: the word alone is not a citation, a named source is."""

import pytest
from audit.checker_lib.uaes.fmea import UaesPfmea


@pytest.mark.parametrize(
    ("text", "cited"),
    [("经验教训：参考F01R10Y776 8D报告", True), ("Lessons learned: 2023 customer complaint #A12", True), ("经验教训 Lessons Learned", False)],
)
def test_the_clause_word_itself_cites_lessons_learned_when_it_names_a_source(text, cited):
    assert (UaesPfmea.lesson(text) is not None) is cited
