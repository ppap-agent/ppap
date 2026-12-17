"""Explicit grant revocation against a silent provider, through public HTTP/UDS."""

from __future__ import annotations

import http.client
import json
import socket
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from agent.execution.gateway import grant_request, local_gateway


def test_gateway_reclaims_an_interrupted_listener_without_displacing_its_successor():
    with tempfile.TemporaryDirectory(prefix="gateway-", dir="/tmp") as directory:
        path = Path(directory) / "gateway.sock"
        with socket.socket(socket.AF_UNIX) as stopped:
            stopped.bind(str(path))
        with local_gateway(path, upstream="https://unused.invalid", model="test", provider_key="unused"):
            with pytest.raises(OSError):
                with local_gateway(path, upstream="https://unused.invalid", model="test", provider_key="unused"):
                    pytest.fail("second gateway displaced the active listener")
            assert grant_request(str(path), "issue", uuid4())["token"]


@pytest.mark.parametrize("stage", ["headers", "body", "terminal"])
@pytest.mark.parametrize("stop", ["revoke", "deadline"])
def test_silent_provider_is_interrupted_and_releases_next_execution(stage: str, stop: str) -> None:
    entered = threading.Event()
    streaming = threading.Event()
    disconnected = threading.Event()
    next_dispatched = threading.Event()
    peers: list[socket.socket] = []
    inputs: list[str] = []
    terminal = b'data: {"type":"response.completed","response":{"usage":{"input_tokens":3,"output_tokens":2}}}\n\n'
    created = b'data: {"type":"response.created"}\n\n'

    class Provider(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args) -> None:
            pass

        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            inputs.append(payload["input"])
            if payload["input"] == "first":
                peers.append(self.connection)
                self.connection.settimeout(5)
                if stage != "headers":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(terminal if stage == "terminal" else created)
                    self.wfile.flush()
                entered.set()
                try:
                    if self.connection.recv(1) == b"":
                        disconnected.set()
                except OSError:
                    pass
                self.close_connection = True
                return
            next_dispatched.set()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(terminal)))
            self.end_headers()
            self.wfile.write(terminal)

    provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    provider.daemon_threads = True
    serving = threading.Thread(target=provider.serve_forever, daemon=True)
    serving.start()

    def upstream(*_args, **_kwargs):
        # Only the external HTTPS adapter is replaced. Provider socket I/O is real.
        return http.client.HTTPConnection("127.0.0.1", provider.server_address[1], timeout=5)

    def post(gateway, token, text):
        connection = http.client.HTTPConnection("127.0.0.1", gateway.http.server_address[1], timeout=5)
        try:
            headers = {"Authorization": "Bearer " + token}
            if text == "first" and stop == "deadline":
                headers["X-PPAP-Deadline"] = str(time.monotonic() + 0.75)
            connection.request("POST", "/v1/responses", body=json.dumps({"model": "test-model", "input": text, "stream": True}), headers=headers)
            response = connection.getresponse()
            prefix = b""
            if text == "first" and stage != "headers":
                expected_prefix = terminal if stage == "terminal" else created
                prefix = response.read(len(expected_prefix))
                assert prefix == expected_prefix
                streaming.set()
            try:
                return response.status, prefix + response.read()
            except http.client.IncompleteRead as error:
                return response.status, prefix + error.partial
        finally:
            connection.close()

    try:
        with (
            tempfile.TemporaryDirectory(prefix="pd-c-", dir="/tmp") as directory,
            patch("agent.execution.gateway.http.client.HTTPSConnection", upstream),
            patch("agent.execution.gateway.RECEIPT_GRACE_SECONDS", 0.25),
        ):
            with local_gateway(Path(directory) / "g.sock", upstream="https://provider.example/v1", model="test-model", provider_key="test-only") as gateway:
                gateway.http.inference_slots = threading.BoundedSemaphore(1)
                first_id, next_id = uuid4(), uuid4()
                first_token = grant_request(str(gateway.socket_path), "issue", first_id)["token"]
                next_token = grant_request(str(gateway.socket_path), "issue", next_id)["token"]
                with ThreadPoolExecutor(max_workers=2) as executor:
                    first = executor.submit(post, gateway, first_token, "first")
                    try:
                        assert entered.wait(2), "first provider request was not dispatched"
                        if stage != "headers":
                            assert streaming.wait(2), "first provider stream was not forwarded"
                        pending = grant_request(str(gateway.socket_path), "usage", first_id)
                        # A request is finished only when its response ends, even after a terminal event.
                        assert pending["in_flight"] and not pending["usage_known"]
                        # Progress on another task renews a grant but cannot renew an individual POST.
                        assert grant_request(str(gateway.socket_path), "revoke" if stop == "revoke" else "renew", first_id) == {"ok": True}
                        following = executor.submit(post, gateway, next_token, "next")
                        assert disconnected.wait(2), "silent provider stayed connected"
                        assert next_dispatched.wait(2), "silent provider retained the inference slot"
                        assert following.result(timeout=2) == (200, terminal)
                        first_result = first.result(timeout=2)
                        if stage == "headers":
                            assert first_result[0] == (403 if stop == "revoke" else 502)
                        else:
                            assert first_result == (200, terminal if stage == "terminal" else created)
                        assert inputs == ["first", "next"]
                        if stop == "deadline":
                            expired = grant_request(str(gateway.socket_path), "usage", first_id)
                            assert expired["completed_requests"] == 0 and not expired["in_flight"] and not expired["usage_known"]
                            assert expired["transport_failure"]["client_request_id"]
                        usage = grant_request(str(gateway.socket_path), "usage", next_id)
                        assert usage == {"completed_requests": 1, "input_tokens": 3, "output_tokens": 2, "usage_known": True, "in_flight": False}
                    finally:
                        for peer in peers:
                            try:
                                peer.shutdown(socket.SHUT_RDWR)
                            except OSError:
                                pass
    finally:
        provider.shutdown()
        provider.server_close()
        serving.join(timeout=2)


def test_files_reviewed_side_by_side_share_a_grant_and_revocation_interrupts_every_request() -> None:
    arrived = threading.Barrier(3, timeout=5)
    disconnected: list[str] = []

    class Provider(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args) -> None:
            pass

        def do_POST(self) -> None:
            text = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["input"]
            self.connection.settimeout(5)
            # Both requests of one execution reach the provider before either is answered.
            arrived.wait()
            try:
                if self.connection.recv(1) == b"":
                    disconnected.append(text)
            except OSError:
                pass
            self.close_connection = True

    provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    provider.daemon_threads = True
    threading.Thread(target=provider.serve_forever, daemon=True).start()

    def upstream(*_args, **_kwargs):
        return http.client.HTTPConnection("127.0.0.1", provider.server_address[1], timeout=5)

    def post(gateway, token, text):
        connection = http.client.HTTPConnection("127.0.0.1", gateway.http.server_address[1], timeout=5)
        try:
            connection.request("POST", "/v1/responses", body=json.dumps({"model": "test-model", "input": text, "stream": True}), headers={"Authorization": "Bearer " + token})
            return connection.getresponse().status
        finally:
            connection.close()

    try:
        with tempfile.TemporaryDirectory(prefix="pd-c-", dir="/tmp") as directory, patch("agent.execution.gateway.http.client.HTTPSConnection", upstream):
            with local_gateway(Path(directory) / "g.sock", upstream="https://provider.example/v1", model="test-model", provider_key="test-only") as gateway:
                # As configured with PPAP_DEEP_REVIEW_CONCURRENCY=2.
                gateway.http.inference_slots = threading.BoundedSemaphore(2)
                execution = uuid4()
                token = grant_request(str(gateway.socket_path), "issue", execution)["token"]
                with ThreadPoolExecutor(max_workers=2) as executor:
                    sent = [executor.submit(post, gateway, token, text) for text in ("file-a", "file-b")]
                    arrived.wait()
                    assert grant_request(str(gateway.socket_path), "usage", execution)["in_flight"]
                    assert grant_request(str(gateway.socket_path), "revoke", execution) == {"ok": True}
                    assert [future.result(timeout=5) for future in sent] == [403, 403]
                deadline = threading.Event()
                for _ in range(50):
                    if len(disconnected) == 2:
                        break
                    deadline.wait(0.05)
                assert sorted(disconnected) == ["file-a", "file-b"]
    finally:
        provider.shutdown()
        provider.server_close()


@pytest.mark.parametrize("phase", ["connect", "release_failed", "draining", "missing_terminal", "invalid_json", "in_progress"])
def test_only_a_request_that_could_have_reached_the_provider_has_uncertain_usage(phase):
    with tempfile.TemporaryDirectory(prefix="pd-c-", dir="/tmp") as directory, patch("agent.execution.gateway.http.client.HTTPSConnection") as provider:
        upstream = provider.return_value
        now = time.monotonic()
        unsent = phase in {"connect", "release_failed"}
        if unsent:

            def timed_out():
                clock.monotonic.return_value += 4
                raise TimeoutError()

            upstream.connect.side_effect = timed_out
        else:
            response = upstream.getresponse.return_value
            response.status = 200
            response.length = 0

            def drip(_size):
                clock.monotonic.return_value += 20
                return b" "

            incomplete = {"missing_terminal": b'data: {"type":"response.created"}\n\n', "invalid_json": b"{", "in_progress": b'{"status":"in_progress"}'}
            response.read1.side_effect = drip if phase == "draining" else [incomplete[phase], b""]
        with local_gateway(Path(directory) / "g.sock", upstream="https://provider.example/v1", model="test-model", provider_key="test-only") as gateway:
            execution = uuid4()
            token = grant_request(str(gateway.socket_path), "issue", execution)["token"]
            if unsent:
                journal = Mock()
                journal.reserve.return_value = None
                if phase == "release_failed":
                    journal.settle.side_effect = OSError
                gateway.http.grants.current(token).checkpoints = journal
            conn = http.client.HTTPConnection("127.0.0.1", gateway.http.server_address[1], timeout=3)
            with patch("agent.execution.gateway.time", wraps=time) as clock:
                clock.monotonic.return_value = now
                body = {"model": "test-model", "input": "read", "stream": phase == "missing_terminal"}
                conn.request("POST", "/v1/responses", json.dumps(body), {"Authorization": "Bearer " + token, "X-PPAP-Deadline": str(now + 5)})
                reply = conn.getresponse()
                if unsent:
                    assert reply.status == 502 and reply.getheader("X-PPAP-Receipt") == ("unknown" if phase == "release_failed" else "not_sent")
                    journal.settle.assert_called_once_with(journal.reserve.call_args.args[1], {"not_sent": True})
                    reply.read()
                    upstream.request.assert_not_called()
                else:
                    if phase == "missing_terminal":
                        with pytest.raises(http.client.IncompleteRead):
                            reply.read()
                    else:
                        assert reply.status == 502 and reply.getheader("X-PPAP-Receipt") == "unknown"
                    upstream.request.assert_called_once()
                    assert clock.monotonic.return_value < now + 60
            conn.close()
            usage = grant_request(str(gateway.socket_path), "usage", execution)
            assert not usage["in_flight"] and not usage["completed_requests"] and usage["usage_known"] == unsent


@pytest.mark.parametrize("reason", ["expired", "disconnected", "revoked"])
def test_requests_that_stop_while_queued_never_reach_provider(reason):
    waiting = threading.Event()
    available = threading.BoundedSemaphore(1)
    available.acquire()

    class Occupied:
        def acquire(self, timeout):
            waiting.set()
            return available.acquire(timeout=timeout)

        def release(self):
            available.release()

    with tempfile.TemporaryDirectory(prefix="pd-c-", dir="/tmp") as directory, patch("agent.execution.gateway.http.client.HTTPSConnection") as provider:
        with local_gateway(Path(directory) / "g.sock", upstream="https://provider.example/v1", model="test-model", provider_key="test-only") as gateway:
            gateway.http.inference_slots = Occupied()
            execution_id = uuid4()
            token = grant_request(str(gateway.socket_path), "issue", execution_id)["token"]
            conn = http.client.HTTPConnection("127.0.0.1", gateway.http.server_address[1], timeout=3)
            deadline = time.monotonic() + (0.25 if reason == "expired" else 5)
            conn.request("POST", "/v1/responses", json.dumps({"model": "test-model", "input": "queued"}), {"Authorization": "Bearer " + token, "X-PPAP-Deadline": str(deadline)})
            assert waiting.wait(1)
            if reason == "disconnected":
                conn.close()
            elif reason == "revoked":
                grant_request(str(gateway.socket_path), "revoke", execution_id)
            else:
                assert conn.getresponse().status == 408
            available.release()
            if reason == "revoked":
                assert conn.getresponse().status >= 400
            conn.close()
        provider.assert_not_called()


@pytest.mark.parametrize("after_headers", [False, True])
def test_revoking_a_connected_grant_cannot_reopen_the_provider_socket(after_headers):
    execution = uuid4()
    sockets = []
    journal = Mock()
    journal.reserve.return_value = None
    settled = threading.Event()
    journal.settle.side_effect = lambda *_: settled.set()

    class Upstream(http.client.HTTPConnection):
        # Exercise HTTPConnection's own header and body writes. Revoke at a
        # precise boundary, without relying on thread scheduling.
        def connect(self):
            self.sock = Mock()
            sockets.append(self.sock)
            if after_headers:
                self.sock.sendall.side_effect = lambda _: gateway.http.grants.revoke(execution)
            else:
                self.sock.settimeout.side_effect = lambda _: gateway.http.grants.revoke(execution)

    with tempfile.TemporaryDirectory(prefix="pd-c-", dir="/tmp") as directory, patch("agent.execution.gateway.http.client.HTTPSConnection", Upstream):
        with local_gateway(Path(directory) / "g.sock", upstream="https://provider.example/v1", model="test-model", provider_key="test-only") as gateway:
            grant = grant_request(str(gateway.socket_path), "issue", execution)
            lease = gateway.http.grants.current(grant["token"])
            lease.checkpoints = journal
            conn = http.client.HTTPConnection(grant["base_url"].split("/")[2], timeout=3)
            try:
                conn.request("POST", "/v1/responses", json.dumps({"model": "test-model", "input": "read"}), {"Authorization": "Bearer " + grant["token"]})
                assert conn.getresponse().status >= 400
            finally:
                conn.close()
            if not after_headers:
                assert settled.wait(1)
                journal.settle.assert_called_once_with(journal.reserve.call_args.args[1], {"not_sent": True})
    assert len(sockets) == 1
    assert sockets[0].sendall.call_count == int(after_headers)
    if after_headers:
        journal.settle.assert_not_called()
        assert not lease.usage_known


@pytest.mark.parametrize(("disconnect", "upstream_error"), [(False, None), (True, None), (False, 408), (False, 502), (False, 504)])
def test_completed_response_and_uncertain_send_are_never_dispatched_twice(disconnect, upstream_error):
    from agent.execution.checkpoints import GuestSteps, ReceiptUnknown

    class Journal:
        def __init__(self):
            self.keys = {}
            self.answers = {}
            self.saved = {}

        def check_active(self):
            pass

        def reserve(self, key, request_id):
            if key in self.keys:
                if self.keys[key] not in self.answers:
                    raise ReceiptUnknown
                return self.answers[self.keys[key]]
            self.keys[key] = request_id
            return None

        def settle(self, request_id, receipt):
            self.answers[request_id] = receipt

        def save(self, slot, data):
            self.saved[slot] = data

        def load(self, slot):
            if slot not in self.saved and set(self.keys.values()) - self.answers.keys():
                raise ReceiptUnknown
            return self.saved.get(slot)

    journal = Journal()
    complete = {"status": "completed", "usage": {"input_tokens": 15, "output_tokens": 16}}

    def invoke(base_url, token, prompt):
        conn = http.client.HTTPConnection(base_url.split("/")[2], timeout=3)
        try:
            conn.request("POST", "/v1/responses", json.dumps({"model": "test-model", "input": prompt}), {"Authorization": "Bearer " + token})
            response = conn.getresponse()
            return response.status, response.read(), response.getheader("X-PPAP-Receipt")
        finally:
            conn.close()

    with tempfile.TemporaryDirectory(prefix="pd-c-", dir="/tmp") as directory, patch("agent.execution.gateway.http.client.HTTPSConnection") as provider:
        upstream = provider.return_value
        response = upstream.getresponse.return_value
        response.status, response.length = 200, 0
        response.read1.side_effect = [json.dumps(complete).encode(), b""]
        execution_id = uuid4()
        for attempt in range(2):
            with local_gateway(Path(directory) / "g.sock", upstream="https://provider.example/v1", model="test-model", provider_key="test-only") as gateway:
                gateway.http.inference_slots = threading.BoundedSemaphore(1)
                grant = grant_request(str(gateway.socket_path), "issue", execution_id)
                token, base = grant["token"], grant["base_url"]
                gateway.http.grants.current(token).checkpoints = journal
                steps = GuestSteps(base, token)
                if not attempt:
                    steps.save("check:0:1", {"clause_id": "R1"})
                assert steps.load("check:0:1") == {"clause_id": "R1"}
                with pytest.raises(ValueError):
                    steps.load("final")
                if disconnect and not attempt:
                    with patch("agent.execution.gateway.Handler.end_headers", side_effect=BrokenPipeError), pytest.raises(http.client.RemoteDisconnected):
                        invoke(base, token, "ok")
                status, raw, _ = invoke(base, token, "ok")
                assert status == 200 and json.loads(raw) == complete
                if upstream_error:
                    response.status = upstream_error
                else:
                    upstream.getresponse.side_effect = ConnectionResetError
                assert invoke(base, token, "unknown") == (409 if attempt else 502, b"", "unknown")
                if not attempt:
                    # The duplicate is local. The original provider send is still unconfirmed.
                    assert invoke(base, token, "unknown") == (409, b"", "unknown")
                    usage = grant_request(str(gateway.socket_path), "usage", execution_id)
                    assert not usage["in_flight"] and not usage["usage_known"]
                    failure = usage["transport_failure"]
                    assert failure["provider_status"] == (upstream_error or 0)
                    assert failure["client_request_id"] == upstream.request.call_args.args[3]["X-Client-Request-Id"]
                with pytest.raises(ReceiptUnknown):
                    steps.load("review:0")
        assert upstream.request.call_count == 2
