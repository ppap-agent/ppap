"""The direct model layer: key and model from the current scope, bounded calls, codes only."""

import json
from unittest.mock import AsyncMock, Mock

import httpcore2
import httpx2 as httpx
import pytest
from documents.ai import AIError, run_json, usage_observer
from documents.model_access import ModelAccess, ModelUnavailable, model_access_scope
from documents.model_calls import model_call_recorder
from pydantic import SecretStr


def reply(text: str, *, usage: bool = True) -> dict:
    body = {
        "id": "resp-controlled",
        "object": "response",
        "created_at": 0,
        "status": "completed",
        "model": "controlled-model",
        "output": [{"type": "message", "id": "msg-controlled", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": text, "annotations": []}]}],
    }
    if usage:
        body["usage"] = {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18, "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}}
    return body


@pytest.fixture
def wire(monkeypatch):
    sent: list[httpx.Request] = []
    answers: list[httpx.Response | Exception] = []

    async def send(client, request, **kwargs):
        sent.append(request)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        answer.request = request
        return answer

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return sent, answers


def access(purpose_model="text-model", **kwargs):
    return ModelAccess(SecretStr("scoped-key"), model=purpose_model, base_url="https://models.example.test/v1", **kwargs)


def test_text_and_vision_use_the_scoped_key_model_and_options(wire, monkeypatch):
    sent, answers = wire
    monkeypatch.setenv("PPAP_MODEL_TEXT_API_KEY", "ambient-key")
    selected = {"text": access("text-model", reasoning_effort="low"), "vision": access("vision-model", reasoning_effort="none")}
    answers += [httpx.Response(200, json=reply('{"capital":"北京"}')), httpx.Response(200, json=reply('{"number":"P-204"}'))]
    schema = {"type": "object", "properties": {"number": {"type": "string"}}, "required": ["number"], "additionalProperties": False, "title": "reading"}
    with model_access_scope(selected.__getitem__):
        text = run_json("probe", instructions="Answer in JSON.", prompt="中国的首都？", max_tokens=50)
        vision = run_json("probe", purpose="vision", prompt="Read.", images=[b"\x89PNG-controlled"], schema=schema, max_tokens=60)
    assert text.output == {"capital": "北京"} and vision.output == {"number": "P-204"}
    assert text.usage() == {"input_tokens": 11, "output_tokens": 7, "source": "provider"}
    first, second = (json.loads(request.content) for request in sent)
    assert all(request.headers["User-Agent"] == "PPAP/1.0" for request in sent)
    assert all(request.headers["Authorization"] == "Bearer scoped-key" for request in sent)
    assert all(str(request.url) == "https://models.example.test/v1/responses" for request in sent)
    assert (first["model"], first["store"], first["max_output_tokens"], first["reasoning"]["effort"]) == ("text-model", False, 50, "low")
    assert second["model"] == "vision-model" and second["reasoning"] == {"effort": "none"}
    assert second["text"]["format"]["type"] == "json_schema"
    assert any(part.get("type") == "input_image" for item in second["input"] for part in item.get("content", []) if isinstance(part, dict))


def test_no_scope_key_means_no_call(wire):
    sent, _ = wire
    with model_access_scope(None), pytest.raises(ModelUnavailable):
        run_json("probe", prompt="x")
    assert sent == []


@pytest.mark.parametrize(
    ("answer", "code", "status", "phase"),
    [
        (httpx.Response(500, json={"error": {"message": "private provider body scoped-key"}}), "provider_status", 500, None),
        (httpx.Response(502, headers={"X-PPAP-Receipt": "token_limit"}), "provider_status", 502, None),
        (httpx.Response(429, json={"error": {"message": "private provider body scoped-key"}}), "provider_status", 429, None),
        (httpx.Response(307, headers={"Location": "https://elsewhere.example.test/v1/responses"}), "request_failed", None, None),
        (httpx.WriteError("private transport detail"), "request_failed", None, "write"),
        (httpx.ReadTimeout("slow"), "timeout", None, "read"),
        (httpx.PoolTimeout("pool busy"), "timeout", None, "pool"),
    ],
)
def test_sdk_errors_are_not_retried_or_redirected_and_hide_provider_text(wire, answer, code, status, phase):
    sent, answers = wire
    answers.append(answer)
    calls = []
    with model_access_scope(access()), usage_observer(lambda task, result, seconds: calls.append(result)):
        with pytest.raises(AIError) as failure:
            run_json("probe", prompt="x")
    assert failure.value.code == code and str(failure.value) == code and failure.value.status == status
    assert failure.value.phase == phase
    assert len(sent) == 1 and calls == [None]


@pytest.mark.parametrize(
    ("source", "status", "receipt", "code"),
    [
        ("grant", 502, "not_sent", "not_sent"),
        ("platform", 502, "not_sent", "provider_status"),
        ("grant", 503, "not_sent", "provider_status"),
        ("grant", 409, "unknown", "receipt_unknown"),
        ("platform", 409, "unknown", "provider_status"),
    ],
)
def test_only_the_gateway_can_confirm_the_send_state(wire, source, status, receipt, code):
    sent, answers = wire
    answers.append(httpx.Response(status, headers={"X-PPAP-Receipt": receipt}))
    with model_access_scope(access(source=source)), pytest.raises(AIError) as failure:
        run_json("ocr_evidence", purpose="vision", prompt="Read.", images=[b"scan"])
    assert failure.value.code == code
    assert len(sent) == 1


@pytest.mark.parametrize(("scenario", "attempts", "code"), [("recover", 2, "ok"), ("exhausted", 2, "request_failed"), ("response_lost", 1, "request_failed")])
def test_only_connection_setup_can_retry_and_the_call_is_recorded_once(monkeypatch, scenario, attempts, code):
    # Exercise the real transport. The wire fixture replaces send() above its connection handling.
    body = json.dumps(reply('{"ok":true}')).encode()
    response = f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
    connections = {
        "recover": [httpcore2.ConnectTimeout(), httpcore2.AsyncMockStream([response])],
        "exhausted": [httpcore2.ConnectError(), httpcore2.ConnectError()],
        "response_lost": [httpcore2.AsyncMockStream([])],
    }
    connect = AsyncMock(side_effect=connections[scenario])
    monkeypatch.setattr(httpcore2.AnyIOBackend, "connect_tcp", connect)
    local = ModelAccess(SecretStr("scoped-key"), model="controlled-model", base_url="http://127.0.0.1/v1")
    kept, observed = Mock(), Mock()
    with model_access_scope(local), model_call_recorder(kept), usage_observer(observed):
        if code == "ok":
            assert run_json("probe", prompt="x").output == {"ok": True}
        else:
            with pytest.raises(AIError, match=code) as failure:
                run_json("probe", prompt="x")
            assert failure.value.phase == ("connect" if scenario == "exhausted" else "read")
    assert connect.await_count == attempts
    observed.assert_called_once()
    kept.write.assert_called_once()
    assert kept.write.call_args.args[0]["code"] == code


def test_one_bounded_correction_of_an_unparsable_answer(wire):
    sent, answers = wire
    answers += [httpx.Response(200, json=reply("not json")), httpx.Response(200, json=reply("still not json"))]
    with model_access_scope(access()), pytest.raises(AIError, match="invalid_output"):
        run_json("probe", prompt="x")
    assert len(sent) == 2


@pytest.mark.parametrize(
    ("stream", "status", "reason", "code"),
    [
        (False, None, None, "ok"),
        (True, "completed", None, "ok"),
        (True, None, None, "receipt_unknown"),
        (True, "empty", None, "receipt_unknown"),
        (True, "incomplete", "max_output_tokens", "token_limit"),
        (False, "incomplete", "max_output_tokens", "token_limit"),
        (True, "incomplete", None, "provider_status"),
        (False, "incomplete", "content_filter", "provider_status"),
    ],
)
def test_direct_json_needs_a_complete_provider_receipt(wire, stream, status, reason, code):
    sent, answers = wire
    kept = Mock()
    text = '{"value":"partial"}'
    body = reply(text)
    if status:
        body["status"] = status
    else:
        del body["status"]
    if reason:
        body["incomplete_details"] = {"reason": reason}
    if stream:
        selected = ModelAccess(SecretStr("key"), model="controlled-model", base_url="https://models.example.test/backend-api/codex")
        events = [
            {"type": "response.created", "response": dict(body, status="in_progress", usage=None, output=[])},
            {"type": "response.output_text.delta", "delta": text, "item_id": "msg-controlled", "output_index": 0, "content_index": 0},
        ]
        if status == "empty":
            events.clear()
        elif status:
            events.append({"type": f"response.{status}", "response": body})
        data = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
        answers.append(httpx.Response(200, headers={"content-type": "text/event-stream"}, content=data))
    else:
        selected = access()
        answers.append(httpx.Response(200, json=body))
    with model_access_scope(selected), model_call_recorder(kept):
        if code == "ok":
            assert run_json("probe", prompt="read").output == {"value": "partial"}
        else:
            with pytest.raises(AIError) as failure:
                run_json("probe", prompt="read")
            assert failure.value.code == code
    assert len(sent) == 1 and json.loads(sent[0].content).get("stream", False) is stream
    record = kept.write.call_args.args[0]
    assert record["code"] == code
    assert (record["answer"] is None) == (code != "ok")
    assert record["usage"] == (None if code == "receipt_unknown" else {"input_tokens": 11, "output_tokens": 7, "source": "provider"})


def test_invalid_scan_text_cannot_join_digits_or_abort_the_result_transaction(wire):
    sent, answers = wire
    kept = Mock()
    answers.append(httpx.Response(200, json=reply(json.dumps({"cells": [{"index": 1, "text": "1\x005"}]}))))
    with model_access_scope(access()), model_call_recorder(kept), pytest.raises(AIError, match="invalid_output"):
        run_json("read-part", purpose="vision", prompt="Read.", images=[b"scan"])
    assert len(sent) == 1
    record = kept.write.call_args.args[0]
    assert record["code"] == "invalid_output" and record["usage"]["output_tokens"] == 7


def test_missing_usage_is_unknown_not_zero(wire):
    _, answers = wire
    answers.append(httpx.Response(200, json=reply('{"ok":true}', usage=False)))
    seen = []
    with model_access_scope(access()), usage_observer(lambda task, result, seconds: seen.append((task, result))):
        result = run_json("probe", prompt="x")
    assert result.output == {"ok": True} and result.usage() is None
    assert seen == [("probe", result)]


def test_ocr_peers_use_separate_recovery_keys_and_same_model_input(wire):
    from documents.ocr.observation import ocr_observation_scope

    sent, answers = wire
    selected = access("vision-model", source="grant")
    answers.extend(httpx.Response(200, json=reply('{"number":"P-204"}')) for _ in range(3))
    with model_access_scope(lambda _: selected):
        for number in (1, 2, 1):
            with ocr_observation_scope(number):
                run_json("read-part", purpose="vision", prompt="Read.", images=[b"same-image"])
    first, peer, retry = sent
    assert first.content == peer.content == retry.content
    assert first.headers["X-PPAP-Scope"] == retry.headers["X-PPAP-Scope"]
    assert first.headers["X-PPAP-Scope"] != peer.headers["X-PPAP-Scope"]


def test_shared_transcription_resumes_after_the_first_consumer_was_saved(wire):
    from documents.model_calls import model_call_scope

    sent, answers = wire
    kept = Mock()
    selected = access("vision-model", source="grant")
    cases = [("a", "1", "first"), ("a", "1", "next"), ("b", "1", "next"), ("a", "2", "next")]
    answers.extend(httpx.Response(200, json=reply('{"ok":true}')) for _ in cases)
    with model_access_scope(lambda _: selected), model_call_recorder(kept):
        for source, page, clause in cases:
            with model_call_scope(target="doc", clause=clause, scan_source=source, scan_page=page, scan_stage="transcription"):
                run_json("read-part", purpose="vision", prompt="Read.", images=[b"same-image"])
    first, resumed, other, next_page = [r.headers["X-PPAP-Scope"] for r in sent]
    assert first == resumed
    assert len({first, other, next_page}) == 3
    assert [call.args[0]["scope"]["clause"] for call in kept.write.call_args_list] == [case[2] for case in cases]
