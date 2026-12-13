import pytest
from corpus_contracts.oracle import original


def test_giant_measurement_failure_names_an_actual_out_of_tolerance_record(request):
    if request.config.getoption("--ftype", default=None) not in (None, "pdf"):
        pytest.skip("Original PDF regression")

    from audit.checkers.li.L01.checker import clause_3
    from audit.contracts import GroupContextInput, RuleInput
    from documents.original import Original

    doc = Original("giant-measurement", original("1-全功能检验报告_巨一.pdf"))
    rules = RuleInput(
        rule_id="reviewed-v2-rules",
        type="全功能检验报告",
        rules=[{"id": "L01:3", "category": "原件检查", "rule_to_check": "规则3"}],
    )
    result = clause_3(doc, GroupContextInput(rules_by_id={doc.file_version_id: rules}))

    assert result.status == "NG"
    assert "原PDF第4页序号103" in result.suggestions
    assert "14.05超出公差范围[14.1, 14.2]" in result.suggestions
    assert "非数值" not in result.suggestions
    assert "序号38，" not in result.suggestions  # The final digit of each third reading wraps onto the next line.
