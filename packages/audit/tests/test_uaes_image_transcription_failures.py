"""A failed image-model request is reported as a failed model request, never as an unreadable original."""

import pytest
from audit.checker_lib.uaes.visual import transcribe_field
from audit.engine.rule_engine.context import GuardStop
from audit.engine.rule_engine.contracts import Decision
from audit.engine.runtime import bind_runtime
from documents.ai import AIError


class _Runtime:
    def __init__(self, failure: Exception) -> None:
        self.failure = failure

    def read_ocr_visual_facts(self, **_request):
        raise self.failure


@pytest.mark.parametrize("code", ["timeout", "invalid_output", "provider_status"])
def test_failed_model_answer_is_a_failed_model_request(code):
    with bind_runtime(_Runtime(AIError(code))), pytest.raises(GuardStop) as stop:  # type: ignore[arg-type]
        transcribe_field(b"png", "prompt", {"type": "object"}, "尺寸图片")
    assert stop.value.decision == Decision.ERR
    assert "模型请求失败" in stop.value.message


def test_other_read_failure_stays_an_unreadable_original():
    with bind_runtime(_Runtime(ValueError("broken image"))), pytest.raises(GuardStop) as stop:  # type: ignore[arg-type]
        transcribe_field(b"png", "prompt", {"type": "object"}, "尺寸图片")
    assert stop.value.decision == Decision.ERR
    assert "原件读取失败" in stop.value.message


def test_warrant_recovers_the_embedded_picture_observation(monkeypatch, tmp_path) -> None:
    from audit.checker_lib.uaes.resources.warrant import PICTURE_SCHEMA
    from audit.checker_lib.uaes.warrant import WarrantFacts
    from audit.contracts import AuditInput, GroupContextInput
    from documents.original import Original

    prompts: list[str] = []

    def provider(*, images, prompt, response_schema):
        assert images == [b"embedded picture"]
        assert response_schema["schema"]["properties"]["kind"]["type"] == "string"
        prompts.append(prompt)
        if len(prompts) == 1:
            raise AIError("invalid_output")
        return {"kind": "imprint", "detail": "圆形盖章印迹"}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", provider)
    original = Original("test-file", tmp_path / "embedded.xls")
    item = AuditInput(audit_id=original.file_version_id, file_url=str(original.path))
    warrant = WarrantFacts(original, GroupContextInput(by_audit_id={item.audit_id: item}))
    result = warrant.transcribe(b"embedded picture", "读取这张嵌入图片", PICTURE_SCHEMA, "嵌入图片")

    assert result == {"kind": "imprint", "detail": "圆形盖章印迹"}
    assert len(prompts) == 2 and "仅输出 JSON 对象" in prompts[1]
