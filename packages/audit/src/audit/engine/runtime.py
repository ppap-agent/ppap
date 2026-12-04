"""Runtime hook protocol for engine-side checkers."""

from __future__ import annotations

import time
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

    def render_pdf_images(self, file_url: str, *, render_all_pages: bool = True) -> list[str]: ...

    def read_ocr_visual_facts(self, *, images: list[bytes], prompt: str, response_schema: dict[str, Any]) -> dict[str, Any]: ...

    def readable_pdf(self, path: str | Path) -> tuple[str, Manifest]: ...


_RUNTIME_VAR: ContextVar[AuditRuntime | None] = ContextVar("ppap_audit_runtime", default=None)


def get_runtime() -> AuditRuntime | None:
    return _RUNTIME_VAR.get()


@contextmanager
def bind_runtime(runtime: AuditRuntime | None) -> Iterator[None]:
    token = _RUNTIME_VAR.set(runtime)
    try:
        yield
    finally:
        _RUNTIME_VAR.reset(token)


_CLAUSE_DEADLINE: ContextVar[float | None] = ContextVar("ppap_clause_deadline", default=None)


def clause_seconds_left() -> float | None:
    """Seconds before the running clause's time limit; None outside a time-limited clause."""
    deadline = _CLAUSE_DEADLINE.get()
    return None if deadline is None else deadline - time.monotonic()


@contextmanager
def bind_clause_deadline(seconds: float) -> Iterator[None]:
    """Let model reads inside a clause size their own time limit to what the clause has left."""
    token = _CLAUSE_DEADLINE.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        _CLAUSE_DEADLINE.reset(token)


@contextmanager
def paused_clause_clock() -> Iterator[None]:
    """Stop the running clause's time limit for work that is not the clause's own (a round's shared preparation).

    The guest arms ``ITIMER_REAL`` for each clause; what was left is re-armed afterwards, and the clause's readable
    deadline moves on by the time spent inside. Outside a time-limited clause this changes nothing.
    """
    import signal

    started = time.monotonic()
    left, _interval = signal.setitimer(signal.ITIMER_REAL, 0)
    deadline = _CLAUSE_DEADLINE.get()
    # Work inside (and the threads it starts with a copy of this context) has no clause limit to size itself to.
    token = _CLAUSE_DEADLINE.set(None)
    try:
        yield
    finally:
        _CLAUSE_DEADLINE.reset(token)
        if deadline is not None:
            # The enclosing bind_clause_deadline still resets to its own value when the clause ends.
            _CLAUSE_DEADLINE.set(deadline + time.monotonic() - started)
        if left > 0:
            signal.setitimer(signal.ITIMER_REAL, left)
