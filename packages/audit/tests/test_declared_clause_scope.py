"""Result contracts for a directly bound clause, independent of the Excel agent."""

from pathlib import Path

import pytest
from audit.clause_scope import ClauseScope
from audit.clauses import clause, na, ok
from audit.contracts import AuditEvidence, EvidenceSource


def result(scope, decision=ok, *, evidence=True):
    source = EvidenceSource(kind="structure", locator='{"kind":"xlsx_cell","sheet":"Sheet","cell":"A2","file_version_id":"target"}', excerpt="样本")
    proof = AuditEvidence(required="structure", used="structure", source_format="xlsx", prepared_format="xlsx", sources=(source,)) if evidence else None

    @clause("test", title="条款")
    def check(doc, batch):
        return decision("符合。", proof, scope=scope)

    return check(Path("sample.xlsx"), category="测试", priority="P1")


def test_all_rows_require_a_complete_scan():
    scope = ClauseScope()
    scope.require_all()
    scope.note_scan(yielded=1, finished=False)
    scope.mark_witness()
    item = result(scope)
    assert item.status == "UNABLE"
    assert "范围不完整" in item.suggestions


def test_existence_requires_a_witness():
    scope = ClauseScope()
    scope.require_one()
    scope.note_scan(yielded=3, finished=True)
    scope.record_execution()
    assert result(scope).status == "UNABLE"
    scope.mark_witness()
    assert result(scope).status == "PASS"


@pytest.mark.parametrize(("count", "declared", "expected"), [(0, False, "ERR"), (0, True, "NA"), (2, False, "ERR"), (2, True, "ERR")])
def test_empty_range_and_rows_without_assertions(count, declared, expected):
    scope = ClauseScope()
    scope.require_all()
    scope.note_scan(yielded=count, finished=True)
    if declared:
        scope.record_empty_scope("NA", "本轮没有适用记录。")
    item = result(scope)
    assert item.status == expected
    assert item.scope == {"total": count, "checked": count, "unknown": 0}
    assert item.empty_scope_basis == ("本轮没有适用记录。" if expected == "NA" else None)


@pytest.mark.parametrize("decision", [ok, na])
def test_unresolved_interpretation_keeps_question_and_blocks_pass_or_na(decision):
    scope = ClauseScope()
    scope.add_question("use", "此处指哪个编号？", [("part", "零件号", "查产品零件号"), ("tool", "工装号", "查工装编号")], sources=[])
    item = result(scope, decision)
    assert item.status == "UNABLE"
    assert item.clarifications[0]["clause_id"] == "test"
    assert item.clarifications[0]["id"] == "use"


def test_unreadable_or_unlocated_fact_cannot_prove_pass():
    scope = ClauseScope()
    scope.record_execution()
    assert result(scope, evidence=False).status == "UNABLE"
    scope.note_unreadable_cell()
    assert result(scope).status == "UNABLE"


def test_collected_failure_survives_later_success():
    scope = ClauseScope()
    scope.enable_ng_collection(5)
    scope.record_ng("第二行数值超差。")
    scope.mark_witness()
    item = result(scope)
    assert item.status == "NG"
    assert "第二行数值超差。" in item.suggestions


def test_unavailable_reader_closes_without_running_business_conditions(tmp_path):
    from contextlib import contextmanager

    from audit.clauses import unable

    stops = []

    @contextmanager
    def read(doc, batch):
        try:
            yield unable("原件无法读取。", None)
        finally:
            stops.append(doc.file_version_id)

    @clause("sample", read=read)
    def decide(facts):
        pytest.fail("unsupported original reached business conditions")

    item = decide(tmp_path / "original.docx")
    assert (item.status, item.suggestions) == ("UNABLE", "原件无法读取。")
    assert stops == ["original.docx"]
