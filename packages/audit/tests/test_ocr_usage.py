"""Direct vision call usage joins the audit that owns the cross-thread request."""

import asyncio

import pytest
from audit.engine.checkers.ocr_visual_facts import request_ocr_visual_facts
from audit.engine.runtime import bind_clause_deadline
from audit.usage import get_token_tracker, track_model_usage
from documents.ai import AIError, AIResult
from documents.model_access import ModelAccess, model_access_scope
from pydantic import SecretStr


@pytest.mark.parametrize(("effort", "deadline"), [("", 120), ("none", 45), ("high", 45)])
def test_a_single_arrow_can_require_reasoning_before_the_first_visible_token(monkeypatch, effort, deadline):
    from audit.kernel.process_flow import BranchSearch

    access = ModelAccess(SecretStr("test"), model="vision", base_url="https://controlled.invalid", reasoning_effort=effort)
    observation = {"box": None, "fully_examined": True}

    async def run(task, **kwargs):
        assert (kwargs["max_tokens"] > 4096) == (effort != "none")
        assert 0 < kwargs["timeout"] <= deadline
        if deadline == 120:
            assert kwargs["timeout"] > 89  # The observed arrow reading took 88.6 seconds.
        assert kwargs["replay"]()[1]["max_output_tokens"] == kwargs["max_tokens"]
        return AIResult(observation)

    monkeypatch.setattr("documents.ai.run_json_async", run)
    with model_access_scope(access), bind_clause_deadline(deadline):
        assert request_ocr_visual_facts(images=[b"page"], prompt="Read", response_schema={"schema": BranchSearch.model_json_schema()}) == observation


@pytest.mark.parametrize("failure", [None, "missing_usage", "transport"])
def test_model_usage_survives_async_thread_bridge_and_unknown_usage(monkeypatch, failure):
    monkeypatch.setenv("PPAP_MODEL_VISION_MODEL", "configured-ocr")
    monkeypatch.setenv("PPAP_MODEL_VISION_API_KEY", "controlled")
    monkeypatch.setenv("PPAP_MODEL_VISION_BASE_URL", "https://controlled.invalid/v1")
    calls = []

    async def run(access, **kwargs):
        calls.append(kwargs)
        if failure == "transport":
            raise ConnectionError("controlled transport failure")
        if failure == "missing_usage":
            return AIResult({"read": True}, model=access.model)
        return AIResult({"read": True}, 11, 7, access.model)

    monkeypatch.setattr("documents.ai._run", run)
    tracker = get_token_tracker()
    previous = tracker.get_current_request_id()
    request_id = tracker.start_request_tracking()

    async def run_inside_event_loop():
        # The synchronous evidence bridge must run its async call in a new thread.
        return request_ocr_visual_facts(images=[b"controlled-image"], prompt="Read", response_schema={"name": "read", "strict": True, "schema": {"type": "object"}})

    try:
        with track_model_usage():
            if failure == "transport":
                with pytest.raises(AIError, match="request_failed"):
                    asyncio.run(run_inside_event_loop())
            else:
                assert asyncio.run(run_inside_event_loop()) == {"read": True}
        summary = tracker.end_request_tracking(request_id).to_dict()
    finally:
        tracker.cleanup_request(request_id)
        tracker.set_current_request_id(previous)
    assert len(calls) == 1 and calls[0]["purpose"] == "vision" and calls[0]["images"] == [b"controlled-image"]
    assert len(summary["llm_calls"]) + summary["unreported_calls_count"] == 1
    if failure:
        # Unknown usage is reported as unknown, never as zero.
        assert summary["unreported_calls_count"] == 1
        assert summary["total_tokens"] is None
        assert summary["usage_complete"] is False
    else:
        assert summary["total_tokens"] == 18
        assert summary["usage_complete"] is True
        receipt = summary["llm_calls"][0]
        assert receipt["model_name"] == "configured-ocr"
        assert receipt["operation"] == "ocr_evidence"
        assert receipt["elapsed_seconds"] >= 0


def test_full_table_has_room_for_more_than_a_single_field_and_records_its_actual_limit(monkeypatch):
    from audit.tools.scan_transcription import TRANSCRIPTION_SCHEMA

    access = ModelAccess(SecretStr("test"), model="vision", base_url="https://controlled.invalid", reasoning_effort="none")

    async def run(task, **kwargs):
        assert kwargs["max_tokens"] > 4096
        assert kwargs["replay"]()[1]["max_output_tokens"] == kwargs["max_tokens"]
        return AIResult({"title": None, "header": [], "tables": []})

    monkeypatch.setattr("documents.ai.run_json_async", run)
    with model_access_scope(access):
        request_ocr_visual_facts(images=[b"page"], prompt="Read", response_schema={"name": "scanned_table", "schema": TRANSCRIPTION_SCHEMA})
