"""One execution's private handoff. No credentials or database handles enter the guest."""

from __future__ import annotations

import http.client
import json
from datetime import datetime
from typing import Any, Protocol
from urllib.parse import urlsplit
from uuid import UUID

STEP_PATH = "/v1/ppap/checkpoint"
MAX_STEP = 16 * 1024 * 1024


class ReceiptUnknown(ValueError):
    """The same model request is already reserved without a confirmed response."""


class Steps(Protocol):
    def load(self, slot: str) -> dict[str, Any] | None: ...
    def save(self, slot: str, data: dict[str, Any]) -> None: ...


class Checkpoints(Steps, Protocol):
    def begin(self, execution_id: UUID) -> datetime: ...
    def check_active(self) -> None: ...
    def reserve(self, key: str, request_id: str) -> dict[str, Any] | None: ...
    def settle(self, request_id: str, receipt: dict[str, Any]) -> None: ...
    def usage(self) -> dict[str, Any]: ...


class GuestSteps:
    """A step is complete only after the current attempt's controller acknowledges it."""

    def __init__(self, base_url: str, token: str):
        endpoint = urlsplit(base_url)
        self.host = endpoint.hostname or "127.0.0.1"
        self.port = endpoint.port
        self.token = token

    def _exchange(self, slot: str, data: dict[str, Any] | None) -> dict[str, Any] | None:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=30)
        try:
            body = json.dumps({"slot": slot, "data": data}, ensure_ascii=False).encode()
            conn.request("POST", STEP_PATH, body, {"Authorization": "Bearer " + self.token})
            response = conn.getresponse()
            raw = response.read(MAX_STEP + 1)
            if response.status == 409:
                raise ReceiptUnknown("audit_model_receipt_unknown")
            if response.status != 200 or len(raw) > MAX_STEP:
                raise ValueError("audit_checkpoint_unavailable")
            return json.loads(raw)
        finally:
            conn.close()

    def load(self, slot: str) -> dict[str, Any] | None:
        return self._exchange(slot, None)

    def save(self, slot: str, data: dict[str, Any]) -> None:
        self._exchange(slot, data)
