"""Per-invocation identity and receipts for calls into a registered clause."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from audit.proofs import Checkpoint


@dataclass
class ClauseExecution:
    identifier: str
    checkpoints: set[Checkpoint] | None


active_clause: ContextVar[ClauseExecution | None] = ContextVar("active_clause", default=None)


def record_checkpoint(check: Checkpoint) -> None:
    run = active_clause.get()
    if run is not None and run.checkpoints is not None:
        run.checkpoints.add(check)
