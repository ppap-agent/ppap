"""Cross-replica audit progress. The leased engine job is the sole execution authority."""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime
from uuid import UUID

from agent.client import DeepError
from agent.protocol import ExecuteRequest
from product.db import connect


def _bytes(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


class AuditCheckpoints:
    def __init__(self, settings, spec: ExecuteRequest) -> None:
        self.settings = settings
        self.spec = spec
        self.execution_id: UUID | None = None
        self._final_only = False

    @contextmanager
    def _active(self):
        spec = self.spec
        with connect(self.settings, "worker") as conn, conn.transaction():
            row = conn.execute(
                """SELECT payload FROM engine.jobs
                   WHERE id = %s AND tenant_id = %s AND audit_round_id = %s AND attempt = %s
                     AND kind = 'audit' AND status = 'leased' AND lease_until > clock_timestamp() FOR SHARE""",
                (spec.job_id, spec.tenant_id, spec.round_id, spec.attempt),
            ).fetchone()
            if (
                not row
                or row[0].get("checker_snapshot_digest") != spec.checker_snapshot_digest
                or row[0].get("executor_revision") != spec.executor_revision
                or row[0].get("model_identity", {}) != spec.model_identity
                or row[0].get("analysis_mode", "standard") != spec.analysis_mode
            ):
                raise ValueError("audit_execution_not_current")
            yield conn

    def begin(self, execution_id: UUID) -> datetime:
        # Fence duplicate RPCs as well as late workers. An attempt can dispatch
        # only once, and another attempt can only resume the same input set.
        with self._active() as conn:
            unknown, final = conn.execute(
                """SELECT EXISTS (SELECT 1 FROM engine.audit_checkpoints
                                  WHERE job_id = %s AND state = 'unknown' AND attempt < %s),
                          EXISTS (SELECT 1 FROM engine.audit_checkpoints
                                  WHERE job_id = %s AND execution_id = %s
                                    AND slot = 'final' AND state = 'saved' AND payload IS NOT NULL)""",
                (self.spec.job_id, self.spec.attempt, self.spec.job_id, execution_id),
            ).fetchone()
            if unknown and not final:
                # Until the previous provider replies, even a changed prompt on
                # replay could otherwise redispatch the same logical operation.
                raise DeepError("deep_receipt_unknown")
            row = conn.execute(
                """INSERT INTO engine.audit_checkpoints AS c(job_id, execution_id, attempt, slot, state, payload)
                   VALUES (%s, %s, %s, 'run', 'saved', %s)
                   ON CONFLICT (job_id, slot) DO UPDATE SET attempt = EXCLUDED.attempt, updated_at = clock_timestamp()
                   WHERE c.execution_id = EXCLUDED.execution_id AND c.attempt < EXCLUDED.attempt
                   RETURNING payload""",
                (self.spec.job_id, execution_id, self.spec.attempt, _bytes({"audit_at": datetime.now().isoformat()})),
            ).fetchone()
            if not row:
                raise ValueError("audit_execution_already_started")
            self.execution_id = execution_id
            self._final_only = final
            return datetime.fromisoformat(json.loads(row[0])["audit_at"])

    def check_active(self) -> None:
        with self._active():
            return

    def load(self, slot: str) -> dict | None:
        if self.spec.attempt == 1:
            return None
        with self._active() as conn:
            row = conn.execute(
                """SELECT payload FROM engine.audit_checkpoints
                   WHERE job_id = %s AND execution_id = %s AND slot = %s AND state = 'saved'""",
                (self.spec.job_id, self.execution_id, slot),
            ).fetchone()
            return json.loads(row[0]) if row else None

    def save(self, slot: str, data: dict) -> None:
        with self._active() as conn:
            conn.execute(
                """INSERT INTO engine.audit_checkpoints(job_id, execution_id, attempt, slot, state, payload)
                   VALUES (%s, %s, %s, %s, 'saved', %s)""",
                (self.spec.job_id, self.execution_id, self.spec.attempt, slot, _bytes(data)),
            )

    def reserve(self, key: str, request_id: str) -> dict | None:
        if self._final_only:
            raise ValueError("audit_execution_already_completed")
        # Persist an intent *before* POST. On transport loss a missing response
        # means unknown, even when the previous replica disappeared immediately.
        with self._active() as conn:
            row = conn.execute(
                """INSERT INTO engine.audit_checkpoints AS c(job_id, execution_id, attempt, slot, state, request_id)
                   VALUES (%s, %s, %s, %s, 'unknown', %s)
                   ON CONFLICT (job_id, slot) DO UPDATE SET attempt = EXCLUDED.attempt, request_id = EXCLUDED.request_id,
                     state = 'unknown', payload = NULL, updated_at = clock_timestamp()
                   WHERE c.state = 'not_sent' AND c.execution_id = EXCLUDED.execution_id RETURNING request_id""",
                (self.spec.job_id, self.execution_id, self.spec.attempt, "model:" + key, request_id),
            ).fetchone()
            if row:
                return None
            receipt = conn.execute(
                """SELECT payload FROM engine.audit_checkpoints WHERE job_id = %s AND execution_id = %s
                     AND slot = %s AND state = 'confirmed'""",
                (self.spec.job_id, self.execution_id, "model:" + key),
            ).fetchone()
            if not receipt or not receipt[0]:
                raise ValueError("audit_model_receipt_unknown")
            return json.loads(receipt[0])

    def settle(self, request_id: str, receipt: dict) -> None:
        # A late receipt may resolve its own request only. It can never save a
        # finding or replace another request's answer after a lease transfer.
        usage = receipt.get("usage") or {}
        counts = [usage.get(name) for name in ("input_tokens", "output_tokens")] if isinstance(usage, dict) else []
        if not counts or any(type(value) is not int or not 0 <= value < 2**63 for value in counts):
            counts = [None, None]
        with connect(self.settings, "worker") as conn, conn.transaction():
            job = conn.execute("SELECT status FROM engine.jobs WHERE id = %s FOR SHARE", (self.spec.job_id,)).fetchone()
            conn.execute(
                """UPDATE engine.audit_checkpoints SET state = %s, payload = %s, input_tokens = %s, output_tokens = %s, updated_at = clock_timestamp()
                   WHERE job_id = %s AND execution_id = %s AND request_id = %s AND attempt = %s AND state = 'unknown'""",
                (
                    "not_sent" if receipt.get("not_sent") else "confirmed",
                    _bytes(receipt) if job and job[0] in {"queued", "leased"} else None,
                    *counts,
                    self.spec.job_id,
                    self.execution_id,
                    request_id,
                    self.spec.attempt,
                ),
            )

    def usage(self) -> dict:
        with self._active() as conn:
            row = conn.execute(
                """SELECT count(*), coalesce(sum(input_tokens),0), coalesce(sum(output_tokens),0),
                          count(*) FILTER (WHERE state = 'unknown' OR input_tokens IS NULL OR output_tokens IS NULL)
                   FROM engine.audit_checkpoints WHERE job_id = %s AND execution_id = %s AND state IN ('confirmed','unknown')""",
                (self.spec.job_id, self.execution_id),
            ).fetchone()
            return {"completed_requests": row[0], "input_tokens": int(row[1]), "output_tokens": int(row[2]), "usage_known": row[3] == 0}
