"""Read UAES visual fields, distinguish unreadable marks, and verify a controlled stamp."""

from __future__ import annotations

from collections.abc import Collection

from audit.clauses import Verdict, read_failure, unable
from audit.contracts import AuditInput
from audit.tools.visual import VisualReadError, VisualReading, observe


def read_visual_fields(item: AuditInput, fields: dict[str, str], *, native: bool, existential_fields: Collection[str] = ()) -> tuple[VisualReading, Verdict | None]:
    """Keep located facts when a visual read stops or the model is unavailable."""
    try:
        reading = observe(item, fields, operation="uaes_original_visual_facts", existential_fields=existential_fields)
    except VisualReadError as exc:
        cause = exc.cause
        reading = VisualReading(dict.fromkeys(fields), frozenset(), exc.sources)
        return reading, read_failure(cause, native=native)
    return reading, unable(reading.unavailable_reason, None) if reading.unavailable_reason is not None else None
