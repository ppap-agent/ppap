"""Result contracts for a directly bound clause and converted PDF missing-structure classification."""

import fitz
import pytest
from audit.clauses import clause
from audit.proofs import ClauseProof, Undetermined, UnreadGap


def test_unavailable_reader_closes_without_running_business_conditions(tmp_path):
    from contextlib import contextmanager

    stops = []

    @contextmanager
    def read(doc, batch):
        try:
            yield ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="unreadable", scope_label="原件", reason="原件无法读取")),))
        finally:
            stops.append(doc.file_version_id)

    @clause("sample", read=read)
    def decide(facts):
        pytest.fail("unsupported original reached business conditions")

    item = decide(tmp_path / "original.docx")
    assert item.status == "UNABLE"
    assert "原件无法读取" in item.suggestions
    assert stops == ["original.docx"]


@pytest.mark.parametrize(("metadata", "expected"), [({"source_pdf_url": "/x.pdf"}, "UNABLE"), ({}, "NG")])
def test_structure_missing_from_a_pdf_conversion_is_unread(metadata, expected):
    from audit.engine.rule_engine import Decision, MissingStructure, ReadAbort
    from audit.engine.rule_engine.context import converted_structure_stop

    assert converted_structure_stop(MissingStructure(Decision.NG, "未找到工作表[主表]"), metadata).status == expected
    assert converted_structure_stop(ReadAbort(Decision.NG, "源错配"), metadata).status == "NG"


@pytest.mark.parametrize(("text", "expected"), [("零件号 材料供应商名称", "NG"), ("零件号 材料规格/尺寸", "UNABLE")])
def test_original_text_layer_decides_a_structure_missing_from_the_conversion(tmp_path, text, expected):
    from audit.engine.rule_engine import Decision, MissingStructure
    from audit.engine.rule_engine.context import converted_structure_stop

    path = tmp_path / "original.pdf"
    with fitz.open() as document:
        document.new_page().insert_text((72, 72), text, fontname="china-s")
        document.save(path)
    stop = MissingStructure(Decision.NG, "缺少列[材料规格/尺寸]", ("材料规格/尺寸",))
    assert converted_structure_stop(stop, {"source_pdf_url": str(path)}).status == expected
