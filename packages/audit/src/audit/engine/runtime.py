"""Runtime hook protocol for engine-side checkers."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, Protocol

from documents.contracts import (
    ConversionArtifact,
    FileRef,
)

if TYPE_CHECKING:
    from audit.tools.scan_transcription import Manifest


class AuditRuntime(Protocol):
    """Optional runtime capabilities provided by app orchestrator."""

    def load_workbook_auto(self, file_ref: FileRef) -> Any: ...

    def convert_pdf_to_excel(
        self,
        file_ref: FileRef,
        *,
        enable_cache: bool = True,
        spec: Any = None,
        doc_type: object | None = None,
    ) -> ConversionArtifact: ...

    def read_ocr_visual_facts(self, *, images: list[bytes], prompt: str, response_schema: dict[str, Any]) -> dict[str, Any]: ...

    def readable_pdf(self, path: str | Path) -> tuple[str, Manifest]: ...


_RUNTIME_VAR: ContextVar[AuditRuntime | None] = ContextVar("ppap_audit_runtime", default=None)


def get_runtime() -> AuditRuntime | None:
    return _RUNTIME_VAR.get()


class ReadPace:
    """Estimate one stage, using actual throughput at the current model and concurrency."""

    def __init__(self, total: int, slots: int) -> None:
        self.waves = math.ceil(total / slots)
        self.started = time.monotonic()
        self.slots = slots

    def completed(self, count: int) -> None:
        report = getattr(get_runtime(), "on_read_estimate", None)
        done, partial = divmod(count, self.slots)
        if report and not partial and 0 < done < self.waves:
            report(math.ceil((time.monotonic() - self.started) * (self.waves - done) / done))


@contextmanager
def bind_runtime(runtime: AuditRuntime | None) -> Iterator[None]:
    token = _RUNTIME_VAR.set(runtime)
    try:
        yield
    finally:
        _RUNTIME_VAR.reset(token)


_CLAUSE_DEADLINE: ContextVar[float | Callable[[], float] | None] = ContextVar("ppap_clause_deadline", default=None)
_LOCAL_WORK: ContextVar[bool] = ContextVar("ppap_local_work", default=False)


def clause_seconds_left() -> float | None:
    """Seconds before the running clause's time limit; None outside a time-limited clause."""
    deadline = _CLAUSE_DEADLINE.get()
    if callable(deadline):
        deadline = deadline()
    return None if deadline is None else deadline - time.monotonic()


@contextmanager
def bind_clause_deadline(seconds: float | Callable[[], float], *, local_work: bool = False) -> Iterator[None]:
    """Deep shares its current idle deadline with each bounded read. Standard budgets only local work."""
    token = _CLAUSE_DEADLINE.set(seconds if callable(seconds) else time.monotonic() + seconds)
    mode = _LOCAL_WORK.set(local_work)
    try:
        yield
    finally:
        _LOCAL_WORK.reset(mode)
        _CLAUSE_DEADLINE.reset(token)


@contextmanager
def model_request_time() -> Iterator[None]:
    """Budget bounded model work once per batch. Only the main guest owns the local signal timer."""
    import signal

    deadline = _CLAUSE_DEADLINE.get()
    if not _LOCAL_WORK.get() or deadline is None or callable(deadline) or threading.current_thread() is not threading.main_thread():
        yield
        return
    started = time.monotonic()
    left, _interval = signal.setitimer(signal.ITIMER_REAL, 0)
    # Work inside (and the threads it starts with a copy of this context) has no clause limit to size itself to.
    token = _CLAUSE_DEADLINE.set(None)
    try:
        yield
    finally:
        _CLAUSE_DEADLINE.reset(token)
        _CLAUSE_DEADLINE.set(deadline + time.monotonic() - started)
        if left > 0:
            signal.setitimer(signal.ITIMER_REAL, left)
