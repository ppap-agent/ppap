"""Signature observations and printed-form layout."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from documents.pdf import PdfSpec

from audit.contracts import AuditEvidence, EvidenceSource
from audit.engine.rule_engine.context import ReadAbort
from audit.tools.visual import VisualReading


@dataclass(frozen=True)
class Mark:
    kind: Literal["supplier_slot", "customer_slot", "unreadable_stamp", "controlled_stamp", "contract_seal"]
    state: Literal["signed", "blank", "visible"]
    source: EvidenceSource


@dataclass(frozen=True)
class PageMarks:
    page: int
    marks: tuple[Mark, ...]
    slots: EvidenceSource | None
    seals: EvidenceSource | None


@dataclass(frozen=True)
class SignatureFacts:
    reading: VisualReading | tuple[PageMarks, ...] | ReadAbort
    evidence: AuditEvidence
    failure: str = ""


@dataclass(frozen=True)
class FormLayout:
    pdf: PdfSpec
    rows: int
    columns: int
