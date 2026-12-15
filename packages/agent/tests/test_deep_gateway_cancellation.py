"""Explicit grant revocation against a silent provider, through public HTTP/UDS."""

from __future__ import annotations

import http.client
import json
import socket
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from agent.execution.gateway import grant_request, local_gateway


@pytest.mark.parametrize("stage", ["headers", "body", "terminal"])
def test_revocation_interrupts_silent_provider_and_releases_next_execution(stage: str) -> None:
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
            connection.request("POST", "/v1/responses", body=json.dumps({"model": "test-model", "input": text, "stream": True}), headers={"Authorization": "Bearer " + token})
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
        with tempfile.TemporaryDirectory(prefix="pd-c-", dir="/tmp") as directory, patch("agent.execution.gateway.http.client.HTTPSConnection", upstream):
            with local_gateway(Path(directory) / "g.sock", upstream="https://provider.example/v1", model="test-model", provider_key="test-only") as gateway:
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
                        assert grant_request(str(gateway.socket_path), "revoke", first_id) == {"ok": True}
                        following = executor.submit(post, gateway, next_token, "next")
                        assert disconnected.wait(2), "revocation did not interrupt the silent provider"
                        assert next_dispatched.wait(2), "revoked provider retained the inference slot"
                        assert following.result(timeout=2) == (200, terminal)
                        first_result = first.result(timeout=2)
                        if stage == "headers":
                            assert first_result[0] == 403
                        else:
                            assert first_result == (200, terminal if stage == "terminal" else created)
                        assert inputs == ["first", "next"]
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


@pytest.mark.parametrize("reason", ["expired", "disconnected", "revoked"])
def test_requests_that_stop_while_queued_never_reach_provider(reason):
    import time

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


@pytest.mark.parametrize("disconnect", [False, True])
def test_completed_response_and_uncertain_send_are_never_dispatched_twice(disconnect):
    from agent.execution.checkpoints import GuestSteps

    class Journal:
        def __init__(self):
            self.keys = {}
            self.answers = {}
            self.saved = {}

        def check_active(self):
            pass

        def reserve(self, key, request_id):
            if key in self.keys:
                return self.answers[self.keys[key]]
            self.keys[key] = request_id
            return None

        def settle(self, request_id, receipt):
            self.answers[request_id] = receipt

        def save(self, slot, data):
            self.saved[slot] = data

        def load(self, slot):
            return self.saved.get(slot)

    journal = Journal()
    complete = {"status": "completed", "usage": {"input_tokens": 15, "output_tokens": 16}}

    def invoke(base_url, token, prompt):
        conn = http.client.HTTPConnection(base_url.split("/")[2], timeout=3)
        try:
            conn.request("POST", "/v1/responses", json.dumps({"model": "test-model", "input": prompt}), {"Authorization": "Bearer " + token})
            response = conn.getresponse()
            return response.status, response.read()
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
                status, raw = invoke(base, token, "ok")
                assert status == 200 and json.loads(raw) == complete
                upstream.getresponse.side_effect = ConnectionResetError
                assert invoke(base, token, "unknown")[0] in {409, 502}
        assert upstream.request.call_count == 2
