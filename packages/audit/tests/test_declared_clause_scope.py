"""Result contract for a directly bound clause with an unavailable original."""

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
