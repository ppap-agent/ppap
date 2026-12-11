"""Result contracts for a directly bound clause, independent of the Excel agent."""

from pathlib import Path

import pytest
from audit.clause_scope import ClauseScope
from audit.clauses import clause, na, ok
from audit.contracts import AuditEvidence, EvidenceSource
from audit.models import ExcelCell


def result(scope, decision=ok, *, evidence=True):
    source = EvidenceSource(kind="structure", file_version_id="target", locator=ExcelCell(sheet="Sheet", cell="A2"), excerpt="样本")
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


@pytest.mark.parametrize(("yielded", "declared", "expected"), [(0, False, "UNABLE"), (0, True, "PASS"), (1, False, "PASS")])
def test_unbound_pass_over_empty_scans_checked_nothing(yielded, declared, expected):
    from audit.clause_scope import finalize_clause

    scope = ClauseScope()
    scope.note_scan(yielded=yielded, finished=True)
    if declared:
        scope.record_empty_scope("PASS", "条文写明没有这样的行时通过。")
    assert finalize_clause(status="PASS", message="", ctx=scope, bound=False)[0] == expected


@pytest.mark.parametrize(("metadata", "expected"), [({"source_pdf_url": "/x.pdf"}, "UNABLE"), ({}, "NG")])
def test_structure_missing_from_a_pdf_conversion_is_unread(metadata, expected):
    from audit.engine.rule_engine import Decision, GuardStop, MissingStructure
    from audit.engine.rule_engine.context import converted_structure_stop

    assert converted_structure_stop(MissingStructure(Decision.NG, "未找到工作表[主表]"), metadata).status == expected
    # A business finding raised as a stop stays what it is.
    assert converted_structure_stop(GuardStop(Decision.NG, "源错配"), metadata).status == "NG"


@pytest.mark.parametrize(("text", "expected"), [("零件号 材料供应商名称", "NG"), ("零件号 材料规格/尺寸", "UNABLE")])
def test_original_text_layer_decides_a_structure_missing_from_the_conversion(tmp_path, text, expected):
    import fitz
    from audit.engine.rule_engine import Decision, MissingStructure
    from audit.engine.rule_engine.context import converted_structure_stop

    path = tmp_path / "original.pdf"
    with fitz.open() as document:
        document.new_page().insert_text((72, 72), text, fontname="china-s")
        document.save(path)
    stop = MissingStructure(Decision.NG, "缺少列[材料规格/尺寸]", ("材料规格/尺寸",))
    # Named nowhere on a text-bearing original: the original lacks it. Named there: the conversion lost it.
    assert converted_structure_stop(stop, {"source_pdf_url": str(path)}).status == expected
