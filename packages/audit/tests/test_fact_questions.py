"""Positive source-question and frozen-observation recovery journeys."""

from copy import deepcopy

import fitz
import pytest
from audit.checker_lib.source import SourceAudit
from audit.checker_lib.source_facts import UnknownFact
from audit.checker_lib.uaes.native import NativeFacts
from audit.contracts import AuditInput, RuleInput
from audit.fact_questions import BooleanFactEvaluation
from openpyxl import Workbook


class SourceQuestions(SourceAudit):
    def checkbox(self):
        return self.visual_result({"sop_checked": "SOP勾选框已选中", "signed": "原件已签字"}, "SOP勾选及签字")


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
    checker = SourceQuestions(
        AuditInput(audit_id="source-version", file_url=str(path)),
        RuleInput(rule_id="rule", rules=[{"id": "R1", "category": "原件勾选"}]),
        resource={"supported_suffixes": [".pdf"], "clauses": {"R1": {"method": "checkbox"}}},
    )
    try:
        original = checker.check(0)
    finally:
        checker.close()
    before = deepcopy(original.model_dump(mode="json"))
    question = original.fact_questions[0]
    assert original.status == "UNABLE"
    assert question.field == "visual.sop_checked"
    assert question.locator == {"kind": "pdf_page", "page": 1}
    assert question.file_version_id == "source-version"
    recovered = BooleanFactEvaluation.model_validate(original.fact_evaluation.model_dump())
    assert recovered.evaluate({question.field: True})[0] == "PASS"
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
        original.field(("零件号",))
    (question,) = stopped.value.questions
    assert question.answer_type == "text" and question.file_version_id == "source-version"
    assert question.locator == {"kind": "xlsx_cell", "sheet": "原件", "cell": "B1"}
    assert "零件号" in question.prompt
    assert any(location == question.locator and version == question.file_version_id for location, _value, version in observed)
    assert stopped.value.evaluation is None
