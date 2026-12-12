"""Positive source-question and frozen-observation recovery journeys."""

from copy import deepcopy

import fitz
import pytest
from audit.checker_lib.source_facts import UnknownFact
from audit.checker_lib.uaes.native import NativeFacts
from audit.clauses import clause
from audit.contracts import AuditInput, GroupContextInput
from audit.engine.checkers.visual_facts import read_original_pdf_visual_facts
from audit.fact_questions import BooleanFactEvaluation, FactQuestion
from audit.proofs import ClauseProof, Undetermined, UnreadGap
from documents.original import Original
from openpyxl import Workbook


@clause("R1")
def check_checkbox(doc: Original, batch: GroupContextInput) -> ClauseProof:
    audit = batch.by_audit_id[doc.file_version_id]
    pages: list[int] = []

    def witness(locator, excerpt, *, visual=False):
        del excerpt, visual
        if isinstance(locator, dict) and isinstance(locator.get("page"), int):
            pages.append(locator["page"])

    fields = {"sop_checked": "SOP勾选框已选中", "signed": "原件已签字"}
    raw = read_original_pdf_visual_facts(audit, fields, witness)
    facts = {f"visual.{k}": (raw.get(k) if isinstance(raw.get(k), bool) else None) for k in fields}
    locator = {"kind": "pdf_page", "page": pages[0]} if pages else {"kind": "file_version"}
    questions = tuple(
        FactQuestion(
            file_version_id=doc.file_version_id,
            field=f"visual.{name}",
            prompt=f"请核对原件：{desc}是否为是？",
            answer_type="boolean",
            locator=locator,
        )
        for name, desc in fields.items()
        if facts[f"visual.{name}"] is None
    )
    evaluation = BooleanFactEvaluation(
        file_version_id=doc.file_version_id,
        description="SOP勾选及签字",
        facts=facts,
    )
    return ClauseProof(
        outcomes=(Undetermined(gap=UnreadGap(point_id="sop-checkbox", scope_label="SOP勾选及签字", reason="原件勾选状态待人工确认")),),
        fact_questions=questions,
        fact_evaluation=evaluation,
    )


def test_located_checkbox_question_preserves_machine_and_recomputes_frozen_facts(tmp_path, monkeypatch):
    path = tmp_path / "source.pdf"
    with fitz.open() as document:
        document.new_page().insert_text((50, 50), "SOP [ ] Signature: Alice")
        document.save(path)
    calls = []

    def observe(images, fields, witness, **kwargs):
        assert len(images) == 1 and "SOP [ ]" in kwargs["context_by_scope"]["pdf:1"]
        witness(images[0].locator, "SOP [ ]", visual=True)
        calls.append("observe")
        return {"sop_checked": None, "signed": True}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.observe_ocr_images", observe)
    doc = Original("source-version", path)
    batch = GroupContextInput(by_audit_id={"source-version": AuditInput(audit_id="source-version", file_url=str(path))})
    original = check_checkbox(doc, batch)
    before = deepcopy(original.model_dump(mode="json"))
    question = original.fact_questions[0]
    assert original.status == "UNABLE"
    assert question.field == "visual.sop_checked"
    assert question.locator.model_dump(mode="json") == {"kind": "pdf_page", "page": 1}
    assert question.file_version_id == "source-version"
    recovered = BooleanFactEvaluation.model_validate(original.fact_evaluation.model_dump())
    assert all(value is True for value in recovered.resolve({question.field: True}).values())
    assert original.model_dump(mode="json") == before
    assert calls == ["observe"]


def test_native_field_question_points_to_original_value_cell(tmp_path):
    path = tmp_path / "source.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "原件"
    sheet.append(["零件号", "=unresolved()"])
    book.save(path)
    book.close()
    observed = []
    original = NativeFacts(str(path), "source-version", lambda locator, value, version: observed.append((locator, value, version)))
    with pytest.raises(UnknownFact) as stopped:
        original.field(("零件号",), field="part-number")
    (question,) = stopped.value.questions
    assert question.field == "part-number" and question.answer_type == "text" and question.file_version_id == "source-version"
    assert question.locator.model_dump(mode="json") == {"kind": "xlsx_cell", "sheet": "原件", "cell": "B1"}
    assert "零件号" in question.prompt
    assert any(location == question.locator and version == question.file_version_id for location, _value, version in observed)
    assert stopped.value.evaluation is None
