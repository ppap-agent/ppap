"""Source failures and checker bugs have different contracts at a bound clause entry."""

from contextlib import contextmanager

import pytest
from audit.clauses import PreparedProof, UnreadableOriginal, clause
from audit.contracts import AuditEvidence
from audit.engine.rule_engine import Decision, ReadAbort
from audit.engine.rule_engine.context import unable
from audit.tools.read import FormInputError
from documents.ai import AIError
from documents.model_access import ModelUnavailable


def proof():
    return AuditEvidence(required="structure", used="none", source_format="xlsx", prepared_format="xlsx")


@contextmanager
def reading(doc, batch):
    yield doc, lambda result: PreparedProof(proof=result.proof if isinstance(result, PreparedProof) else result, evidence=proof())


@pytest.mark.parametrize("bug", [KeyError, AttributeError])
def test_checker_bug_reaches_executor_as_original_exception_without_logging_its_payload(tmp_path, caplog, bug):
    @clause("sample:1", read=reading)
    def check(doc):
        raise bug("customer-original-or-secret")

    with pytest.raises(bug):
        check(tmp_path / "source.xlsx")
    assert [record.getMessage() for record in caplog.records if record.name == "audit.clauses"] == [f"Clause sample:1: {bug.__name__}"]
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
def test_known_reading_outcomes_keep_status_and_finished_evidence(tmp_path, exception, status, caplog):
    @clause("sample:2", read=reading)
    def check(doc):
        raise exception

    result = check(tmp_path / "source.xlsx")
    assert (result.status, result.evidence) == (status, proof())
    if status == "ERR":
        assert f"Clause sample:2: {type(exception).__name__}" in caplog.text
        assert str(exception) not in result.suggestions + caplog.text


@pytest.mark.parametrize(("decision", "status"), [(Decision.NG, "UNABLE"), (Decision.ERR, "ERR")])
def test_standalone_clause_distinguishes_a_read_gap_from_a_technical_failure(tmp_path, decision, status):
    @clause("sample:4", title="控制计划量具覆盖")
    def check(doc, batch):
        raise ReadAbort(decision, "关联控制计划未能读取")

    result = check(tmp_path / "original.xlsx", priority="P2")
    assert (result.status, result.priority) == (status, "P2")
    if decision == Decision.ERR:
        assert result.proof is None and result.diagnostic_points[0].kind == "execution_failed"
    else:
        assert [point.kind for point in result.proof.proof_points()] == ["unread_gap"]
        assert result.proof.cited_sources() == ()


@pytest.mark.parametrize(("extension", "expected"), [(".txt", "UNABLE"), (".xlsx", "ERR")])
def test_early_exits_keep_bound_metadata_and_report_no_executed_checks(tmp_path, extension, expected):
    @clause("sample:3", title="供方签字", formats=frozenset({".xlsx"}))
    def check(doc, batch):
        assert doc.path.suffix == ".xlsx", "unsupported formats must not enter the checker"
        raise UnreadableOriginal("原件无法打开。", proof())

    result = check(tmp_path / ("original" + extension), category="签署信息", priority="P2")
    assert (result.clause_id, result.classification, result.item, result.priority) == ("sample:3", "签署信息", "供方签字", "P2")
    assert (result.status, result.checks_performed) == (expected, None)
    if extension == ".xlsx":
        assert result.evidence == proof()
    else:
        assert result.proof is not None
        assert result.evidence is not None and result.evidence.used == "none" and result.evidence.sources == ()
