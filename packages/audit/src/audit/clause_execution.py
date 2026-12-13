"""Per-invocation identity and receipts for calls into a registered clause."""

from __future__ import annotations

from contextlib import ExitStack
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from audit.proofs import Checkpoint, ImageReading, OpticalField, TextReading
    from audit.tools.scan_transcription import Manifest


@dataclass(frozen=True)
class FrozenObservations:
    text_readings: tuple[TextReading, ...]
    image_readings: tuple[ImageReading, ...]
    optical_fields: tuple[OpticalField, ...] = ()


@dataclass
class ClauseExecution:
    identifier: str
    checkpoints: set[Checkpoint] | None
    target: str = ""
    supplied: FrozenObservations | None = None
    collect_images: bool = False
    image_readings: list[ImageReading] = field(default_factory=list)
    text_readings: list[TextReading] = field(default_factory=list)
    scans: dict[str, tuple[str, Manifest]] = field(default_factory=dict)
    resources: ExitStack = field(default_factory=ExitStack)


active_clause: ContextVar[ClauseExecution | None] = ContextVar("active_clause", default=None)


def record_checkpoint(check: Checkpoint) -> None:
    run = active_clause.get()
    if run is not None and run.checkpoints is not None:
        run.checkpoints.add(check)
