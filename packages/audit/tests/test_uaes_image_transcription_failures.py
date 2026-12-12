"""A failed image-model request is reported as a failed model request, never as an unreadable original."""

import pytest
from audit.checker_lib.uaes.visual import transcribe_field
from audit.engine.rule_engine.context import ReadAbort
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
    with bind_runtime(_Runtime(AIError(code))), pytest.raises(ReadAbort) as stop:  # type: ignore[arg-type]
        transcribe_field(b"png", "prompt", {"type": "object"}, "尺寸图片")
    assert stop.value.decision == Decision.ERR
    assert "模型请求失败" in stop.value.message


def test_other_read_failure_stays_an_unreadable_original():
    with bind_runtime(_Runtime(ValueError("broken image"))), pytest.raises(ReadAbort) as stop:  # type: ignore[arg-type]
        transcribe_field(b"png", "prompt", {"type": "object"}, "尺寸图片")
    assert stop.value.decision == Decision.ERR
    assert "原件读取失败" in stop.value.message


def test_warrant_recovers_the_embedded_picture_observation(monkeypatch) -> None:
    from audit.checker_lib.uaes.resources.warrant import _EMBEDDED_CORRECTION, EMBEDDED_FACTS, EMBEDDED_READ

    prompts: list[str] = []
    actual = {"seal": True, "seal_text": "生产专用章", "handwriting": False, "detail": "圆形盖章印迹"}

    def provider(*, images, prompt, response_schema):
        assert images == [b"embedded picture"]
        assert response_schema["schema"] == EMBEDDED_FACTS
        prompts.append(prompt)
        return {**actual, "seal": "false"} if len(prompts) == 1 else actual

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", provider)
    result = transcribe_field(b"embedded picture", EMBEDDED_READ, EMBEDDED_FACTS, "零件提交保证书上的图片", output_correction=_EMBEDDED_CORRECTION)
    assert result == actual
    assert prompts == [EMBEDDED_READ, EMBEDDED_READ + "\n" + _EMBEDDED_CORRECTION]


@pytest.mark.parametrize("change", ["wrong_value", "verdict", "omitted"])
def test_untrusted_ocr_cannot_replace_the_requested_facts(monkeypatch, change):
    from audit.checker_lib.uaes.resources.warrant import EMBEDDED_FACTS, EMBEDDED_READ

    answer = {"seal": False, "seal_text": None, "handwriting": False, "detail": "未见盖章"}
    if change == "verdict":
        answer["verdict"] = "PASS"
    elif change == "wrong_value":
        answer["seal"] = "false"
    else:
        del answer["handwriting"]
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **_: answer)
    with pytest.raises(ReadAbort) as stop:
        transcribe_field(b"picture", EMBEDDED_READ, EMBEDDED_FACTS, "保证书")
    assert stop.value.decision == Decision.ERR
