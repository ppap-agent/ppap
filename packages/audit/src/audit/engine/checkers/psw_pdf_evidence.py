"""Shared PSW original-page PDF evidence helpers."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import fitz

from audit.contracts import AuditInput, EvidenceDiagnostic, EvidenceSource
from audit.contracts import AuditResultItem as AuditResult
from audit.models import PdfPage
from audit.tools.read import evidence_source

from .psw_evidence_trace import (
    DIAGNOSTIC_VISUAL_RUNTIME_ERROR,
    EvidenceUse,
    psw_fact_summary,
    with_psw_evidence,
)
from .psw_visual_evidence import PSW_RULE_FIELDS, evaluate_psw_observation

logger = logging.getLogger(__name__)


def _original_pdf_sources(
    audit: AuditInput,
    observations: Sequence[tuple[dict[str, Any], str, bool]],
) -> tuple[tuple[EvidenceSource, ...], tuple[EvidenceDiagnostic, ...]]:
    """Bind observations to original pages before creating evidence sources."""
    if not observations:
        return (), ()
    if Path(audit.file_url).suffix.casefold() != ".pdf":
        return tuple(evidence_source(audit.audit_id, raw, excerpt, visual=visual) for raw, excerpt, visual in observations), ()
    from documents.pdf.observations import valid_pdf_bbox

    original = Path(audit.file_url).read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    expected = (audit.file_metadata or {}).get("source_sha256") or (audit.file_metadata or {}).get("sha256")
    if expected and expected != digest:
        raise ValueError("Frozen PDF identity changed")
    located = []
    with fitz.open(stream=original, filetype="pdf") as document:
        for raw, excerpt, visual in observations:
            page = raw.get("page")
            if (
                raw.get("kind") != "pdf_region"
                or raw.get("file_version_id") != audit.audit_id
                or raw.get("source_sha256") != digest
                or raw.get("coordinate_system") != "pdf_points_unrotated"
                or type(page) is not int
                or not 1 <= page <= len(document)
            ):
                continue
            original_page = document[page - 1]
            original_page.set_rotation(0)
            region = raw.get("bbox")
            if isinstance(region, list) and valid_pdf_bbox(region, original_page.rect.width, original_page.rect.height):
                location = PdfPage(page=page, region=(region[0], region[1], region[2], region[3]))
                located.append(EvidenceSource(file_version_id=audit.audit_id, kind="visual" if visual else "structure", locator=location, excerpt=excerpt[:500], source_sha256=digest))
    diagnostics: tuple[EvidenceDiagnostic, ...] = ()
    if len(located) != len(observations):
        diagnostics = (EvidenceDiagnostic(code="unlocated_pdf_observation", stage="structure", severity="error", message="PDF 读取未能定位到原件位置。", blocks_pass=True),)
    return tuple(located), diagnostics


def run_psw_pdf_fact_rule(
    audit_file: AuditInput,
    rule_no: int,
    *,
    cache: dict[Any, Any] | None = None,
    slot_count: int = 10,
) -> AuditResult:
    """Evaluate one PSW visual/scope rule directly against original PDF pages."""
    from audit.engine.checkers.visual_facts import read_original_pdf_visual_facts
    from audit.tools.visual import VisualFactsUnavailable

    from .psw_scope import evaluate_psw_pdf_rule

    observations: list[tuple[dict[str, Any], str, bool]] = []

    def witness(locator: dict[str, object], excerpt: str, *, visual: bool = False) -> None:
        if locator.get("fact") and locator["fact"] not in {*PSW_RULE_FIELDS[rule_no], "psw_reference_content"}:
            return
        observations.append((locator, excerpt, visual))

    page_cache = cache if cache is not None else {}
    facts: dict[str, object] = {}
    try:
        batch_fields = {field: description for number, requirements in PSW_RULE_FIELDS.items() if number <= slot_count for field, description in requirements.items()}
        facts, result = evaluate_psw_pdf_rule(
            audit_file,
            rule_no,
            witness,
            page_cache,
            lambda: read_original_pdf_visual_facts(
                audit_file, PSW_RULE_FIELDS[rule_no], witness, operation=f"psw_rule_{rule_no}", cache=page_cache, batch_fields=batch_fields or PSW_RULE_FIELDS[rule_no]
            ),
        )
        diagnostic = None
        if result.status == "UNABLE":
            diagnostic = EvidenceDiagnostic(code="psw.visual.fact_unconfirmed", stage="visual", severity="warning", message="原生或OCR模型证据未能确认所需事实，请核对原件。")
    except VisualFactsUnavailable:
        result = evaluate_psw_observation(rule_no, {})
        diagnostic = EvidenceDiagnostic(code="psw.visual.fact_unconfirmed", stage="visual", severity="warning", message="当前原件不能提供可确认的视觉事实，请核对原件。")
    except Exception as exc:
        result = AuditResult(classification="PSW", item=f"PSW - 规则{rule_no}", priority="P0", status="ERR", suggestions=f"视觉证据读取失败（{type(exc).__name__}）。")
        diagnostic = EvidenceDiagnostic(code=DIAGNOSTIC_VISUAL_RUNTIME_ERROR, stage="visual", severity="error", message="视觉证据读取发生技术错误，未形成业务判断。")
    sources, location_diagnostics = _original_pdf_sources(audit_file, observations)
    source_kinds = {"visual" if visual else "structure" for _, _, visual in observations}
    evidence_used: EvidenceUse = "both" if source_kinds == {"structure", "visual"} else "visual" if "visual" in source_kinds else "structure" if source_kinds else "none"
    if rule_no == 3:
        metadata = audit_file.file_metadata or {}
        digest = metadata.get("source_sha256") or metadata.get("sha256")
        summary = {
            "rule": 3,
            "status": result.status,
            "source_sha256": digest if isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest) else None,
            "evidence_used": evidence_used,
            "facts": psw_fact_summary(facts),
        }
        logger.warning("PSW seal decision: %s", json.dumps(summary, sort_keys=True, separators=(",", ":")))
    metadata = dict(audit_file.file_metadata or {})
    if Path(audit_file.file_url).suffix.casefold() == ".pdf":
        metadata.setdefault("source_pdf_url", audit_file.file_url)
    metadata.setdefault("pdf_conversion_strategy", "local_pdf_to_xlsx")
    trace_audit = audit_file.model_copy(update={"file_metadata": metadata})
    traced = with_psw_evidence(
        result,
        audit=trace_audit,
        rule_no=rule_no,
        used=evidence_used,
        diagnostics=(diagnostic,) if diagnostic is not None else (),
        sources=sources,
    )
    if traced.evidence is not None:
        carrier = "native_pdf" if Path(audit_file.file_url).suffix.casefold() == ".pdf" else "original_image"
        strategies = (carrier, "ocr_llm") if "visual" in source_kinds else (carrier,)
        evidence = traced.evidence.model_copy(
            update={
                "conversion_strategies": strategies,
                "prepared_format": "pdf" if carrier == "native_pdf" else "png",
                "diagnostics": (*traced.evidence.diagnostics, *location_diagnostics),
            }
        )
        traced = traced.model_copy(update={"evidence": evidence})
    return traced


__all__ = [
    "_original_pdf_sources",
    "run_psw_pdf_fact_rule",
]
