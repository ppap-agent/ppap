"""Model call records at the local gateway (#360).

A direct call (text, vision) from the guest hands its own record to the gateway; every other request (the deep
review agent) is recorded as sent and answered. No record carries the provider key or the grant, and a record the
host cannot keep never changes the call.
"""

import base64
import http.client
import json
import ssl
from contextlib import contextmanager
from io import BytesIO
from threading import BoundedSemaphore, Thread
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from agent.execution.gateway import Gateway, Grants
from agent.execution.guest_model import GatewayCallLog, ModelProtocolError
from documents.ai import AIError, run_json
from documents.model_access import ModelAccess, model_access_scope
from documents.model_calls import CALL_HEADER, model_call_recorder
from pydantic import SecretStr

# As deployed: one model frozen for text and the deep review.
IDENTITY = {"source": "platform", "provider": "responses-compatible", "model": "text-m", "vision_model": "text-m", "coding_model": "text-m", "revision": "r" * 64, "deployment": "d" * 64}
PROVIDER_KEY = "sk-" + "provider-0123456789abcdef"
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic image bytes"
REPLY = {
    "id": "resp-controlled",
    "object": "response",
    "created_at": 0,
    "status": "completed",
    "model": "text-m",
    "output": [{"type": "message", "id": "msg-1", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": '{"relation":"supports"}', "annotations": []}]}],
    "usage": {"input_tokens": 5, "output_tokens": 3, "total_tokens": 8, "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}},
}


class Log:
    """What the host keeps, as RoundCallLog does: a direct call's record only for a call the gateway forwarded."""

    def __init__(self, fail: bool = False) -> None:
        self.seen_calls: list[str] = []
        self.begun = 0
        self.records: list[tuple[dict, dict, bool]] = []
        self.fail = fail

    def seen(self, call_id):
        self.seen_calls.append(call_id)

    def begin(self):
        self.begun += 1

    def write(self, record, images, *, exchange=False):
        if self.fail:
            raise OSError("object store unavailable")
        if not exchange and record["call_id"] not in self.seen_calls:
            raise ValueError("unknown_model_call")
        self.records.append((record, dict(images), exchange))


@contextmanager
def gateway(log, *, grants=None, occupied=False):
    access = ModelAccess(api_key=SecretStr(PROVIDER_KEY), model="text-m", base_url="https://text.example.test/v1", revision="a" * 64, reasoning_effort="medium")
    with patch("agent.execution.gateway.http.client.HTTPSConnection") as upstream:
        upstream.return_value.getresponse.side_effect = lambda: type("R", (), {"status": 200, "read1": BytesIO(json.dumps(REPLY).encode()).read1})()
        if grants is None:
            grants = Grants("unconfigured", require_binding=True)
        server = Gateway(("127.0.0.1", 0), grants, "https://unconfigured.invalid", lambda: "")
        if occupied:
            server.inference_slots = BoundedSemaphore(0)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            execution_id = uuid4()
            with grants.bind(execution_id, IDENTITY, lambda purpose: access, log):
                token = grants.issue(execution_id)
            yield f"http://127.0.0.1:{server.server_address[1]}/v1", token, upstream
        finally:
            server.shutdown()
            thread.join()
            server.server_close()


def guest_call(base_url, token, *, timeout=10):
    """A checker's text call in the guest: the grant is its only credential, the gateway its only recorder."""
    grant = ModelAccess(api_key=SecretStr(token), model="text-m", base_url=base_url, source="grant", revision="r" * 64, reasoning_effort="low")
    with model_access_scope(lambda purpose: grant), model_call_recorder(GatewayCallLog(base_url, token)):
        return run_json("rule_text_evidence", instructions="judge", prompt="原文片段", max_tokens=50, timeout=timeout)


def agent_request(base_url, token, *, stream=False):
    """The deep review agent's own request, with an inline image."""
    image = {"type": "input_image", "image_url": "data:image/png;base64," + base64.b64encode(PNG).decode()}
    body = {"model": "text-m", "input": [{"role": "user", "content": [{"type": "input_text", "text": "look"}, image]}]}
    if stream:
        body["stream"] = True
    port = int(base_url.split(":")[2].split("/")[0])
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        client.request("POST", "/v1/responses", json.dumps(body), {"Authorization": "Bearer " + token})
        response = client.getresponse()
        return response.status, response.read()
    finally:
        client.close()


def test_direct_call_recovers_before_post_without_repeating_the_model_request():
    import select
    import time

    log = Log()
    with gateway(log) as (base_url, token, upstream):
        start = time.monotonic()

        def reconnect():
            if clock.monotonic.return_value < start + 175:
                raise ssl.SSLEOFError()

        def advance(r, w, x, timeout):
            clock.monotonic.return_value += timeout
            return select.select(r, w, x, 0)

        upstream.return_value.connect.side_effect = reconnect
        with patch("agent.execution.gateway.time", wraps=time) as clock, patch("agent.execution.gateway.select") as sockets:
            sockets.select.side_effect = advance
            clock.monotonic.return_value = start
            assert guest_call(base_url, token, timeout=327).output == {"relation": "supports"}
    upstream.return_value.request.assert_called_once()
    assert len(log.records) == 1


def test_certificate_failure_is_not_retried_or_charged_as_an_unknown_send():
    log = Log()
    with gateway(log) as (base_url, token, upstream):
        upstream.return_value.connect.side_effect = ssl.SSLCertVerificationError()
        with pytest.raises(AIError, match="not_sent"):
            guest_call(base_url, token)
    upstream.return_value.connect.assert_called_once()
    upstream.return_value.request.assert_not_called()
    assert not log.records


def test_queued_call_and_missing_post_receipt_have_distinct_outcomes():
    log = Log()
    with gateway(log, occupied=True) as (base_url, token, upstream):
        with pytest.raises(AIError, match="queue_timeout"):
            guest_call(base_url, token, timeout=2)
        upstream.assert_not_called()
    with gateway(log) as (base_url, token, upstream):
        upstream.return_value.getresponse.side_effect = http.client.RemoteDisconnected
        with pytest.raises(AIError, match="receipt_unknown"):
            guest_call(base_url, token)
        upstream.return_value.request.assert_called_once()
    [(record, _, _)] = log.records
    assert record["code"] == "receipt_unknown"
    assert (record["transport_phase"], record["transport_error"], record["provider_status"]) == ("provider_headers", "RemoteDisconnected", 0)
    assert {"queue_ms", "connect_ms", "write_ms"} <= record["gateway_ms"][0].keys()


def test_missing_receipt_after_headers_keeps_the_status_of_its_own_request():
    log = Log()
    with gateway(log) as (base_url, token, upstream):
        upstream.return_value.getresponse.side_effect = None
        response = upstream.return_value.getresponse.return_value
        response.status = 200
        response.read1.side_effect = [b"{", ConnectionResetError()]
        with pytest.raises(AIError, match="receipt_unknown"):
            guest_call(base_url, token)
        upstream.return_value.request.assert_called_once()
    [(record, _, _)] = log.records
    assert (record["transport_phase"], record["transport_error"], record["provider_status"], record["response_bytes"]) == ("provider_read", "ConnectionResetError", 200, 1)


@pytest.mark.parametrize("newline", [b"\n", b"\r\n", b"\r"], ids=["lf", "crlf", "cr"])
def test_sse_receipt_accepts_multiple_data_lines_and_split_separators(newline):
    log = Log()
    stream = newline.join([b'\xef\xbb\xbfdata:{"type":"response.completed",', b": keep-alive", b'data: "response":' + json.dumps(REPLY).encode() + b"}", b"", b""])
    with gateway(log) as (base_url, token, upstream), patch("agent.execution.gateway.streams_only", return_value=True):
        response = Mock(status=200, length=0)
        response.read1.side_effect = [bytes([byte]) for byte in stream] + [b""]
        upstream.return_value.getresponse.side_effect = [response]
        assert guest_call(base_url, token).output == {"relation": "supports"}
        upstream.return_value.request.assert_called_once()


@pytest.mark.parametrize("events", [("response.failed", "response.completed"), ("response.completed", "error"), ("response.completed", "response.completed")])
def test_contradictory_stream_cannot_supply_a_reusable_answer(events):
    log = Log()
    replies = (REPLY, {**REPLY, "output": []} if events[0] == events[1] else REPLY)
    stream = b"".join(b"data: " + json.dumps({"type": kind, "response": reply}).encode() + b"\n\n" for kind, reply in zip(events, replies, strict=True))
    with gateway(log) as (base_url, token, upstream), patch("agent.execution.gateway.streams_only", return_value=True):
        response = Mock(status=200, length=0)
        response.read1.side_effect = [stream, b""]
        upstream.return_value.getresponse.side_effect = [response]
        with pytest.raises(AIError, match="receipt_unknown"):
            guest_call(base_url, token)
        upstream.return_value.request.assert_called_once()
    [(record, _, _)] = log.records
    assert record["answer"] is None
    assert record["transport_phase"] == "provider_read" and record["last_event"] == events[-1]
    assert record["transport_error"] == "ConflictingProviderEvents"


def test_review_does_not_price_a_stream_from_two_conflicting_usage_receipts():
    log = Log()
    events = ({"type": "response.failed", "response": {"usage": {"input_tokens": count, "output_tokens": 3}}} for count in (5, 8))
    wire = b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)
    with gateway(log) as (base_url, token, upstream), patch("agent.execution.gateway.streams_only", return_value=True):
        upstream.return_value.getresponse.side_effect = [Mock(status=200, length=0, read1=BytesIO(wire).read1)]
        assert agent_request(base_url, token)[0] == 502
    [(record, _, _)] = log.records
    assert record["transport_error"] == "ConflictingProviderEvents"
    assert record["usage"] is None and record["response"] is None


def test_interrupted_stream_keeps_the_last_committed_event_without_accepting_or_reposting_the_unfinished_answer():
    log = Log()
    created = b'data: {"type":"response.created"}\n\n'
    unfinished = b'data: {"type":"response.completed","response":' + json.dumps(REPLY).encode() + b"}\n"
    with gateway(log) as (base_url, token, upstream), patch("agent.execution.gateway.streams_only", return_value=True):
        response = Mock(status=200, length=0)
        response.read1.side_effect = [created, unfinished, b""]
        upstream.return_value.getresponse.side_effect = [response]
        with pytest.raises(AIError, match="receipt_unknown"):
            guest_call(base_url, token)
        upstream.return_value.request.assert_called_once()
    [(record, _, _)] = log.records
    assert record["provider_status"] == 200 and record["http_status"] == 502 and record["answer"] is None
    assert record["last_event"] == "response.created" and record["pending_bytes"] == len(unfinished)


@pytest.mark.parametrize("stream_only", [True, False])
def test_output_limit_keeps_the_receipt_without_accepting_or_resending_a_partial_vision_answer(stream_only):
    # Even a parseable output is not a complete observation.
    response = {**REPLY, "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}
    raw = json.dumps(response).encode()
    if stream_only:
        raw = b'data: {"type":"response.incomplete","response":' + raw + b"}\n\n"
    grants, log, journal = Grants("unconfigured", require_binding=True), Log(), Mock()
    journal.reserve.return_value = None
    with gateway(log, grants=grants) as (base_url, token, upstream), patch("agent.execution.gateway.streams_only", return_value=stream_only):
        lease = grants.current(token)
        lease.checkpoints = journal
        upstream.return_value.getresponse.side_effect = lambda: type("R", (), {"status": 200, "read1": BytesIO(raw).read1})()
        grant = ModelAccess(SecretStr(token), model="text-m", base_url=base_url, source="grant")
        with model_access_scope(lambda _: grant), model_call_recorder(GatewayCallLog(base_url, token)):
            for _ in range(2):
                with pytest.raises(AIError, match="^token_limit$"):
                    run_json("ocr_evidence", purpose="vision", prompt="Read", images=[PNG], schema={"type": "object", "properties": {}})
                journal.reserve.return_value = journal.settle.call_args.args[1]
        upstream.return_value.request.assert_called_once()
        journal.settle.assert_called_once()
        assert "body" not in journal.reserve.return_value
        usage = grants.usage(lease.execution_id)
        assert (usage["completed_requests"], usage["input_tokens"], usage["output_tokens"]) == (1, 5, 3)
    [(record, _, _)] = log.records
    assert record["code"] == "token_limit" and record["answer"] is None
    assert (record["provider_status"], record["http_status"], record["last_event"]) == (200, 502, "response.incomplete" if stream_only else "none")
    assert (record["usage"]["input_tokens"], record["usage"]["output_tokens"]) == (5, 3)


@pytest.mark.parametrize("event", ["response.completed", "response.failed", "error", "http_error"])
def test_direct_output_correction_keeps_paid_usage_and_the_final_outcome(event):
    def stream(kind, response):
        data = {"type": kind, "response": response} if response else {"type": kind, "message": "private provider detail"}
        raw = b"data: " + json.dumps(data).encode() + b"\n\n"
        return Mock(status=200, length=0, read1=BytesIO(raw).read1)

    invalid = json.loads(json.dumps(REPLY))
    invalid["usage"]["input_tokens_details"]["cached_tokens"] = 2
    invalid["usage"]["output_tokens_details"]["reasoning_tokens"] = 1
    invalid["output"][0]["content"][0]["text"] = "invalid JSON"
    log = Log()
    with gateway(log) as (base_url, token, upstream), patch("agent.execution.gateway.streams_only", return_value=True):
        final = Mock(status=503) if event == "http_error" else stream(event, None if event == "error" else REPLY)
        upstream.return_value.getresponse.side_effect = [stream("response.completed", invalid), final]
        if event == "response.completed":
            assert guest_call(base_url, token).output == {"relation": "supports"}
        else:
            # A proxy status cannot settle the correction. A model failure event can.
            with pytest.raises(AIError, match="receipt_unknown" if event == "http_error" else "provider_status"):
                guest_call(base_url, token)
        assert upstream.return_value.request.call_count == 2
    [(record, _, _)] = log.records
    if event == "response.completed":
        assert record["code"] == "ok" and "transport_error" not in record
    else:
        assert record["answer"] is None and record["http_status"] == 502
        assert (record["provider_status"], record["last_event"]) == ((503, "none") if event == "http_error" else (200, event))
        assert "private provider detail" not in json.dumps(record)
    usage = record["usage"]
    assert usage["input_tokens_details"]["cached_tokens"] == 2 and usage["output_tokens_details"]["reasoning_tokens"] == 1
    if event in ("error", "http_error"):
        assert record["usage_known"] is False
        assert (usage["input_tokens"], usage["output_tokens"]) == (5, 3)
    else:
        assert (usage["input_tokens"], usage["output_tokens"]) == (10, 6)


def test_direct_output_correction_does_not_count_a_restored_answer_again():
    grants, log, journal = Grants("unconfigured", require_binding=True), Log(), Mock()
    invalid = json.loads(json.dumps(REPLY))
    invalid["output"][0]["content"][0]["text"] = "invalid JSON"
    journal.reserve.side_effect = [{"status": 200, "stream": False, "body": base64.b64encode(json.dumps(invalid).encode()).decode()}, None]
    with gateway(log, grants=grants) as (base_url, token, upstream):
        grants.current(token).checkpoints = journal
        assert guest_call(base_url, token).output == {"relation": "supports"}
        upstream.return_value.request.assert_called_once()
    [(record, _, _)] = log.records
    assert (record["usage"]["input_tokens"], record["usage"]["output_tokens"]) == (5, 3)


@pytest.mark.parametrize("events", [("response.failed",), ("response.incomplete",), ("error",), ("error", "response.failed"), ("response.failed", "error")])
def test_stream_failure_reaches_the_agent_but_is_never_an_answer_on_resume(events):
    grants, log, journal = Grants("unconfigured", require_binding=True), Log(), Mock()
    journal.reserve.return_value = None
    limited = "response.incomplete" in events
    code = "token_limit" if limited else "ProviderStatus"
    response = {**REPLY, "incomplete_details": {"reason": "max_output_tokens"}}
    # A standalone failed event can omit its response. A companion error
    # notification carries neither a second result nor a second charge.
    usage = REPLY["usage"] if limited or len(events) == 2 else None
    data = [{"type": kind, "code": "server_error" if kind == "error" else "private-detail", **({"response": response} if kind != "error" and usage else {})} for kind in events]
    wire = b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in data)
    with gateway(log, grants=grants) as (base_url, token, upstream):
        grants.current(token).checkpoints = journal
        upstream.return_value.getresponse.side_effect = lambda: type("R", (), {"status": 200, "read1": BytesIO(wire).read1})()
        assert agent_request(base_url, token, stream=True) == (200, wire)
        journal.reserve.return_value = journal.settle.call_args.args[1]
        journal.settle.assert_called_once()
        assert journal.reserve.return_value == {"status": 502, "code": code, "usage": usage}
        assert agent_request(base_url, token, stream=True)[0] in (409, 502)
        upstream.return_value.request.assert_called_once()
    [(record, _, _)] = log.records
    assert record["code"] == code and record["response"] is None
    assert record["last_event"] == events[-1] and record["provider_status"] == 200
    assert record.get("provider_error") == ("server_error" if "error" in events else None)
    assert "private-detail" not in json.dumps(record)
    assert record["usage"] == usage


def test_each_model_call_is_recorded_once_without_key_or_grant():
    log = Log()
    with gateway(log) as (base_url, token, upstream):
        assert guest_call(base_url, token).output == {"relation": "supports"}
        assert agent_request(base_url, token)[0] == 200
    (direct, kept, exchange), (sent, images, exchanged) = log.records
    # The direct call: its own record, under the call the gateway forwarded, naming who really answered.
    assert not exchange and log.seen_calls == [direct["call_id"]]
    assert (direct["kind"], direct["task"], direct["code"], json.loads(direct["answer"])) == ("text", "rule_text_evidence", "ok", {"relation": "supports"})
    assert direct["identity"] == {"host": "text.example.test", "model": "text-m", "reasoning_effort": "low", "revision": "a" * 64, "source": "platform"}
    assert kept == {}
    # The agent's request as sent and answered; the image is kept once, apart, by digest.
    assert exchanged and log.begun == 1
    digest = next(iter(images))
    assert images == {digest: PNG}
    assert sent["request"]["input"][0]["content"][1]["image_url"] == f"<image sha256:{digest}>"
    assert sent["request"]["store"] is False and sent["response"] == REPLY and sent["code"] == "ok"
    assert sent["identity"]["host"] == "text.example.test"
    for call in (direct, sent):
        (timings,) = call["gateway_ms"]
        assert {"queue_ms", "connect_ms", "wait_headers_ms", "wait_body_ms", "read_ms"} <= timings.keys()
        assert all(type(value) is int and value >= 0 for value in timings.values())
    # The call's name never leaves the gateway, and no record holds the provider key or the grant.
    assert all(set(call.args[3]) == {"Authorization", "Content-Type", "User-Agent", "X-Client-Request-Id"} for call in upstream.return_value.request.call_args_list)
    assert CALL_HEADER not in json.dumps([call.args[3] for call in upstream.return_value.request.call_args_list])
    stored = json.dumps([record for record, _images, _exchange in log.records], ensure_ascii=False)
    assert PROVIDER_KEY not in stored and token not in stored


@pytest.mark.parametrize(
    ("method", "error", "phase"),
    [("request", ssl.SSLEOFError, "provider_request"), ("getresponse", http.client.RemoteDisconnected, "provider_headers")],
)
def test_provider_disconnect_before_headers_is_reported_once_without_replay(method, error, phase):
    log = Log()
    grants = Grants("unconfigured", require_binding=True)
    with gateway(log, grants=grants) as (base_url, token, upstream):
        execution_id = grants.current(token).execution_id
        getattr(upstream.return_value, method).side_effect = error
        status, _ = agent_request(base_url, token)
    assert status == 502
    upstream.return_value.request.assert_called_once()
    [(record, _, exchange)] = log.records
    assert exchange and log.begun == 1
    assert (record["code"], record["provider_status"], record["usage"]) == (error.__name__, 0, None)
    usage = grants.usage(execution_id)
    assert not usage["in_flight"] and not usage["usage_known"] and usage["completed_requests"] == 0
    assert usage["transport_failure"]["phase"] == phase


def test_a_record_the_host_cannot_keep_never_changes_the_call():
    with gateway(Log(fail=True)) as (base_url, token, _upstream):
        assert guest_call(base_url, token).output == {"relation": "supports"}
        assert agent_request(base_url, token) == (200, json.dumps(REPLY).encode())


def test_a_record_needs_the_grant_and_a_forwarded_call():
    log = Log()
    with gateway(log) as (base_url, token, _upstream):
        record = {"call_id": uuid4().hex, "purpose": "text", "model": "text-m"}
        with pytest.raises(ModelProtocolError, match="403"):
            GatewayCallLog(base_url, "x" * 64).write(record, {})
        # A call the gateway never forwarded has no record to keep.
        with pytest.raises(ModelProtocolError, match="503"):
            GatewayCallLog(base_url, token).write(record, {})
    assert log.records == []


def test_target_scoped_gateway_paths_preserve_per_file_attribution_under_concurrency():
    log = Log()
    with gateway(log) as (base_url, token, _upstream):
        port = int(base_url.split(":")[2].split("/")[0])
        for target_id in ("file-a", "file-b"):
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                body = {"model": "text-m", "input": f"check {target_id}"}
                client.request("POST", f"/v1/targets/{target_id}/responses", json.dumps(body), {"Authorization": "Bearer " + token})
                resp = client.getresponse()
                assert resp.status == 200
                resp.read()
            finally:
                client.close()
    assert [record["scope"] for record, _images, exchange in log.records if exchange] == [
        {"stage": "review", "target": "file-a"},
        {"stage": "review", "target": "file-b"},
    ]
