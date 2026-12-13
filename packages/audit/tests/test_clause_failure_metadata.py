"""Source failures and checker bugs have different contracts at a bound clause entry."""

from dataclasses import replace

import pytest
from audit.checkers.uaes.U01.checker import clause_1
from audit.clauses import UnreadableOriginal
from audit.contracts import AuditEvidence
from audit.engine.rule_engine import Decision, ReadAbort
from audit.engine.rule_engine.context import unable
from audit.tools.read import FormInputError
from documents.ai import AIError
from documents.model_access import ModelUnavailable


def proof():
    return AuditEvidence(required="structure", used="none", source_format="xlsx", prepared_format="xlsx")


def fail(monkeypatch, error):
    def read(*args):
        raise error

    monkeypatch.setattr("audit.clauses._derive", read)


@pytest.mark.parametrize("bug", [KeyError, AttributeError])
def test_checker_bug_reaches_executor_as_original_exception_without_logging_its_payload(tmp_path, caplog, bug, monkeypatch):
    fail(monkeypatch, bug("customer-original-or-secret"))
    with pytest.raises(bug):
        clause_1(tmp_path / "source.xlsx")
    assert "customer-original-or-secret" not in caplog.text


@pytest.mark.parametrize(
    ("exception", "status"),
    [
        (FormInputError("source-details"), "ERR"),
        (AIError("provider-details"), "ERR"),
        (ModelUnavailable(), "UNABLE"),
        (unable("未能辨认表头"), "UNABLE"),
        (ReadAbort(Decision.NG, "关联控制计划未定位表头"), "UNABLE"),
    ],
)
def test_read_failure_separates_unavailable_facts_from_technical_errors(exception, status):
    from audit.clauses import read_failure

    failure = read_failure(exception)
    assert ("ERR" if failure.failed else "UNABLE") == status
    if status == "ERR":
        assert str(exception) not in failure.message


@pytest.mark.parametrize(("decision", "status"), [(Decision.NG, "UNABLE"), (Decision.ERR, "ERR")])
def test_standalone_clause_distinguishes_a_read_gap_from_a_technical_failure(tmp_path, decision, status, monkeypatch):
    fail(monkeypatch, ReadAbort(decision, "关联控制计划未能读取"))
    result = clause_1(tmp_path / "original.xlsx", priority="P2")
    assert (result.status, result.priority) == (status, "P2")
    if decision == Decision.ERR:
        assert result.proof is None and result.diagnostic_points[0].kind == "execution_failed"
    else:
        assert [point.kind for point in result.proof.proof_points()] == ["unread_gap"]
        assert result.proof.cited_sources() == ()


@pytest.mark.parametrize(("extension", "expected"), [(".txt", "UNABLE"), (".xlsx", "ERR")])
def test_early_exits_keep_bound_metadata_and_report_no_executed_checks(tmp_path, extension, expected, monkeypatch):
    check = replace(clause_1, title="供方签字", formats=frozenset({".xlsx"}))
    if extension == ".xlsx":
        fail(monkeypatch, UnreadableOriginal("原件无法打开。", proof()))
    result = check(tmp_path / ("original" + extension), category="签署信息", priority="P2")
    assert (result.clause_id, result.classification, result.item, result.priority) == (clause_1.identifier, "签署信息", "供方签字", "P2")
    assert (result.status, result.checks_performed) == (expected, None)
    if extension == ".xlsx":
        assert result.evidence == proof()
    else:
        assert result.proof is not None
        assert result.evidence is not None and result.evidence.used == "none" and result.evidence.sources == ()
