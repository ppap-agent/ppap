"""Source-bound operands for composing audit checks. These types do not make business decisions."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from audit.contracts import AuditEvidence, EvidenceSource
from audit.engine.rule_engine.fluent import Row, Sheet


@dataclass(frozen=True, slots=True)
class FieldFact:
    """One bound field: never substitute the header's location or a nearby cell for its value."""

    role: str
    state: Literal["known", "blank", "missing", "unresolved"]
    value: object
    header: EvidenceSource | None
    source: EvidenceSource | None
    # Only an explicitly unit-bearing role may inherit its own header's suffix.
    unit: str | None


def read_field(row: Row, role: str, *, cite: Callable[[Any, int, int], EvidenceSource], uncomputed: Callable[[Sheet, int, int], bool]) -> FieldFact:
    """Bind facts from a Fluent row; the source reader supplies original-address and formula observations."""
    column = row.columns.get(role)
    if column is None:
        return FieldFact(role, "missing", None, None, None, None)
    observed = row.observation(role)
    header_row, unit = column.heading_for(row.row_index, row.section.header_row)
    header = cite(row.ws, header_row, column.header_col)
    source = cite(row.ws, row.row_index, column.header_col)
    state = observed.state
    if state == "blank" and uncomputed(Sheet(row.ctx, row.ws), row.row_index, column.header_col):
        state = "unresolved"
    return FieldFact(role, state, observed.value, header, source, unit)


@dataclass(frozen=True, slots=True)
class SourceCoverage:
    """Coverage of a selected source's table read, not evidence that its missing entries are absent."""

    version: str
    name: str
    limitation: str
    conversion: AuditEvidence | None
