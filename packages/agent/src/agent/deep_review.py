"""Deep review: after the Suite programs ran, Pi checks each clause result against the originals.

Pi confirms a result, amends evidence, or proposes typed outcomes. The guest
checks the proof against the frozen originals. The host checks it again
against the frozen inputs and rules before merging a correction.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from audit.checker_core import ExecutionSnapshot, FrozenTarget, ProofChecker, proof_text_reader
from audit.models import EvidenceSource, ExcelCell, ExcelRange, Locator, coerce_locator, public_locator
from audit.proofs import (
    BlockedGap,
    ClauseCriteria,
    ClauseProof,
    Met,
    NotApplicable,
    PointOutcome,
    ReadScope,
    RuleGap,
    TargetDefect,
    Undetermined,
    Violated,
)
from documents.original import Original
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

logger = logging.getLogger(__name__)

Decision = Literal["confirmed", "corrected", "amend_evidence"]
# Why one target was not deep-reviewed; it keeps its program result.
DEGRADE_REASONS = frozenset({"deep_timeout", "deep_review_failed", "deep_review_invalid", "deep_input_missing"})
REVIEW_ATTEMPTS = 2
MAX_EVIDENCE = 12
_IMAGES = frozenset({"png", "jpg", "jpeg", "webp"})
# Review structural citations use the same original coordinates as the program.
_REVIEW_LOCATOR_KINDS = frozenset({"xlsx_cell", "xlsx_range", "pdf_page", "pdf_cell", "docx_paragraph", "docx_cell"})


class CitedEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_version_id: str = Field(min_length=1, max_length=128)
    kind: Literal["structure", "visual"] = "structure"
    locator: dict[str, Any]
    excerpt: str = Field(min_length=1, max_length=500)


class PointEdit(BaseModel):
    """The program owns the point, source role and frozen locator. Pi proposes only a verbatim excerpt."""

    model_config = ConfigDict(extra="forbid", strict=True)
    point_id: str = Field(min_length=1)
    source_index: int = Field(ge=0)
    action: Literal["replace_excerpt", "add_excerpt", "narrow_to_cell"]
    cell: str | None = None
    excerpt: str = Field(min_length=1, max_length=500)


class ClauseReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    clause_id: str = Field(min_length=1, max_length=256)
    decision: Decision
    base_receipt: str | None = None
    patches: list[PointEdit] = Field(default_factory=list)
    reason: str = Field(min_length=1, max_length=2000)
    outcomes: list[PointOutcome] = Field(default_factory=list, max_length=MAX_EVIDENCE)
    scope: ReadScope | None = None


class DeepReview(BaseModel):
    """What Pi writes to execution.json for one target."""

    model_config = ConfigDict(extra="forbid")

    file_version_id: str = Field(min_length=1, max_length=128)
    reviews: list[ClauseReview] = Field(max_length=512)

    @field_validator("reviews", mode="before")
    @classmethod
    def isolate_invalid_proofs(cls, rows: Any) -> Any:
        if not isinstance(rows, list):
            return rows
        parsed = []
        for row in rows:
            try:
                parsed.append(ClauseReview.model_validate(row))
            except ValidationError:
                if not isinstance(row, dict) or not isinstance(row.get("clause_id"), str) or row.get("decision") not in {"corrected", "amend_evidence"}:
                    raise
                # Keep the clause identity. An empty proposal is rejected, never interpreted as agreement.
                parsed.append(ClauseReview(clause_id=row["clause_id"], decision="corrected", reason="条款证明格式无效"))
        return parsed


# ---------------------------------------------------------------- guest side


def _normalize(value: object) -> str:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return re.sub(r"\s+", "", "" if value is None else str(value))


def _same_number(left: str, right: str) -> bool:
    try:
        return float(left) == float(right)
    except ValueError:
        return False


def _suffix(filename: str) -> str:
    return Path(filename).suffix.lower().lstrip(".")


class OriginalReader:
    """Reads frozen originals for excerpt checks. Each original is parsed at most once, also for files reviewed side by side."""

    def __init__(self, snapshot: ExecutionSnapshot, sources: Mapping[str, bytes], directory: Path, *, audit_at: datetime | None = None) -> None:
        self.snapshot = snapshot
        self._audit_at = audit_at or datetime.now()
        self.inputs = {item.file_version_id: item for item in snapshot.inputs}
        self._sources, self._directory = sources, directory
        self._paths: dict[str, Path] = {}
        self._read = proof_text_reader(self._paths)
        self._lock = threading.Lock()

    def _stage(self, version: str) -> None:
        if version not in self._paths and version in self._sources:
            path = self._directory / f"{len(self._paths)}-original.{_suffix(self.inputs[version].filename) or 'bin'}"
            path.write_bytes(self._sources[version])
            self._paths[version] = path

    def search_inputs(self, version: str):
        from agent.execution.audit_runtime import original_group

        with self._lock:
            for identity in self.inputs:
                self._stage(identity)
            return Original(version, self._paths[version]), original_group(self.snapshot, self._paths, self._audit_at)

    def table_original(self, version: str) -> Original | None:
        with self._lock:
            self._stage(version)
            return self._read.table_original(version)

    def excel_error(self, version: str, locator: Locator) -> str | None:
        with self._lock:
            self._stage(version)
            return self._read.excel_error(version, locator)

    def text_window(self, version: str, area: ExcelRange, *, written_only: bool = False) -> bool:
        with self._lock:
            self._stage(version)
            return self._read.text_window(version, area, written_only=written_only)

    def locator_exists(self, version: str, locator: Locator) -> bool:
        with self._lock:
            self._stage(version)
            return self._read.locator_exists(version, locator)

    def __call__(self, version: str, locator: Locator) -> str | None:
        with self._lock:
            self._stage(version)
            try:
                return self._read(version, locator)
            except ValueError:
                return None

    def unique_operand_cell(self, version: str, area: Mapping[str, Any], cell: str, operand: str) -> bool:
        """Narrow a frozen range only if the whole range is readable and exactly one cell contains the operand."""
        values = self(version, coerce_locator(area))
        return values is not None and values.split("\0").count(operand) == 1 and self(version, ExcelCell(sheet=area["sheet"], cell=cell)) == operand

    def text_at(self, version: str, locator: Mapping[str, Any], *, verbatim: bool = False) -> str | None:
        typed = coerce_locator(locator)
        text = self(version, typed)
        if text is None or verbatim:
            return text
        return _normalize(text.replace("\0", "") if isinstance(typed, ExcelRange) else text)


def _typed_locator(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in _REVIEW_LOCATOR_KINDS:
        return None
    if raw.get("region") is not None and (not isinstance(raw["region"], (list, tuple)) or None in raw["region"]):
        return None
    return public_locator(dict(raw))


def check_evidence(item: CitedEvidence, reader: OriginalReader, unavailable: frozenset[str], *, verbatim: bool = False) -> tuple[dict[str, Any] | None, str]:
    """A product EvidenceSource for one cited excerpt, or why it does not check out."""
    version = item.file_version_id
    if version not in reader.inputs or version in unavailable:
        return None, "file_not_in_round"
    locator = _typed_locator(item.locator)
    if locator is None:
        return None, "locator_invalid"
    kind = _suffix(reader.inputs[version].filename)
    if item.kind == "visual":
        # A visual fact (seal, signature, picture) is read by Pi; its locator must still exist.
        # A scanned PDF page has no text layer and stays UNABLE (no visual reading of scans).
        if kind in _IMAGES:
            if locator != {"kind": "pdf_page", "page": 1}:
                return None, "locator_invalid"
        elif kind != "pdf" or locator["kind"] != "pdf_page" or not reader.text_at(version, locator):
            return None, "visual_needs_image_or_text_page"
    else:
        try:
            original = reader.text_at(version, locator, verbatim=verbatim)
        except Exception as exc:  # A damaged original is an unverifiable citation, not a crash.
            logger.warning("deep_review_original_unreadable %s: %s", type(exc).__name__, str(exc)[:200])
            return None, "original_unreadable"
        if original is None:
            return None, "locator_not_in_original"
        if locator["kind"] == "pdf_page" and not original:
            return None, "scanned_page"
        excerpt = item.excerpt if verbatim else _normalize(item.excerpt)
        if not excerpt or "\0" in excerpt or excerpt not in original and (verbatim or not (locator["kind"] == "xlsx_cell" and _same_number(excerpt, original))):
            return None, "excerpt_not_in_original"
    return {"file_version_id": version, "kind": item.kind, "locator": locator, "excerpt": item.excerpt[:500]}, ""


def _receipt(finding: Mapping[str, Any], snapshot_digest: str) -> str:
    # Bind the entire frozen round (including file bytes, rules and checker), the target,
    # and the exact program result. A different finding cannot borrow a valid edit.
    payload = json.dumps([snapshot_digest, finding], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def _point_sources(point: Mapping[str, Any]) -> list[dict[str, Any]]:
    kind = point.get("kind")
    if kind == "target_defect":
        expect = point["expect"]
        authority = [expect["authority_source"]] if expect["kind"] == "equals" else []
        return [point["source"], *authority, *point.get("unit_sources", ())]
    if kind == "conflict_defect":
        return [point["left_source"], point["right_source"], *point.get("extra_sources", ())]
    return list(point.get("sources") or ())


def _point_operand(point: Mapping[str, Any], source_index: int) -> str | None:
    kind = point.get("kind")
    if kind == "conflict_defect" and source_index in (0, 1):
        return str(point["left_value" if source_index == 0 else "right_value"])
    if kind == "target_defect":
        if source_index == 0:
            return str(point.get("actual") or "") or None
        if source_index == 1 and point["expect"]["kind"] == "equals":
            return str(point["expect"]["authority_value"])
    return None


def _editable_points(finding: Mapping[str, Any]) -> list[dict[str, Any]]:
    if (raw_proof := finding.get("proof")) is not None:
        try:
            proof = ClauseProof.model_validate(raw_proof)
        except ValidationError as exc:
            raise ValueError("point_missing_or_ambiguous") from exc
        return [point.model_dump(mode="json") for point in proof.proof_points()]
    return []


def _supports_source_edit(point: Mapping[str, Any], edit: PointEdit, old: Mapping[str, str], location: Mapping[str, Any]) -> bool:
    # An existing quote may be expanded, never replaced with another sentence on the same
    # page just because that sentence is real. A misquote can be corrected outright when
    # the rule already identifies the exact operand of this cell (not via similarity).
    prior, proposed = old.get("excerpt"), edit.excerpt
    if prior and prior in proposed:
        return True
    if edit.action != "replace_excerpt" or location.get("kind") != "xlsx_cell":
        return False
    operand = _point_operand(point, edit.source_index)
    return operand is not None and proposed == operand


def _narrowed(area: dict, cell: str | None) -> dict:
    from openpyxl.utils.cell import coordinate_to_tuple, range_boundaries

    if area.get("kind") != "xlsx_range" or not cell or _typed_locator({"kind": "xlsx_cell", "cell": cell, "sheet": area["sheet"]}) is None:
        raise ValueError("cell_not_in_point_range")
    row, col = coordinate_to_tuple(cell)
    x1, y1, x2, y2 = range_boundaries(f"{area['start']}:{area['end']}")
    if not (x1 <= col <= x2 and y1 <= row <= y2):
        raise ValueError("cell_not_in_point_range")
    return {k: v for k, v in area.items() if k not in {"start", "end"}} | {"kind": "xlsx_cell", "cell": cell}


def _source_edits(finding: Mapping[str, Any], patches: Sequence[PointEdit], snapshot: ExecutionSnapshot):
    points = _editable_points(finding)
    indexed = {p["point_id"]: p for p in points}
    if len(indexed) != len(points) or not patches:
        raise ValueError("point_missing_or_ambiguous")
    originals = {f.file_version_id: f.sha256 for f in snapshot.inputs}
    cited = (finding.get("evidence") or {}).get("sources") or []
    visited = set()
    for patch in patches:
        key = patch.point_id, patch.source_index
        point = indexed.get(patch.point_id)
        sources = _point_sources(point) if point is not None else []
        if key in visited or patch.source_index >= len(sources):
            raise ValueError("point_source_missing_or_ambiguous")
        assert point is not None
        visited.add(key)
        old = sources[patch.source_index]
        if old not in cited or old.get("kind") != "structure":
            raise ValueError("point_source_not_verifiable")
        location = old.get("locator")
        if not isinstance(location, dict):
            raise ValueError("point_source_not_verifiable")
        version = old.get("file_version_id")
        digest = old.get("source_sha256")
        if version not in originals or digest is not None and digest != originals[version] or _typed_locator(location) is None:
            raise ValueError("point_source_not_verifiable")
        if patch.action == "narrow_to_cell":
            operand = _point_operand(point, patch.source_index)
            if operand is None or patch.excerpt != operand:
                raise ValueError("point_evidence_not_supported")
            location = _narrowed(location, patch.cell)
        elif patch.cell is not None:
            raise ValueError("unexpected_point_location")
        elif not _normalize(patch.excerpt) or patch.excerpt == old.get("excerpt"):
            raise ValueError("point_evidence_unchanged")
        elif not _supports_source_edit(point, patch, old, location):
            raise ValueError("point_evidence_not_supported")
        yield patch, old, CitedEvidence(file_version_id=version, locator=location, excerpt=patch.excerpt)


def _patched_proof(baseline: ClauseProof, patches: Sequence[Mapping[str, Any]]) -> tuple[ClauseProof, list[dict[str, Any]]]:
    proof_data = baseline.model_dump(mode="json")
    points: dict[str, dict[str, Any]] = {}
    for outcome in proof_data["outcomes"]:
        if outcome["kind"] in {"violated", "undetermined"}:
            point = outcome["defect" if outcome["kind"] == "violated" else "gap"]
            points[point["point_id"]] = point
    originals = {point_id: _point_sources(point) for point_id, point in points.items()}
    replaced: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []
    for edit in patches:
        point = points[edit["point_id"]]
        idx = edit["source_index"]
        old = originals[edit["point_id"]][idx]
        new = {**old, "excerpt": edit["excerpt"]}
        if edit["action"] == "narrow_to_cell":
            new["locator"] = _narrowed(old["locator"], edit["cell"])
        kind = point["kind"]
        if edit["action"] != "add_excerpt":
            if kind == "target_defect":
                has_auth = point["expect"]["kind"] == "equals"
                if idx == 0:
                    point["source"] = new
                elif has_auth and idx == 1:
                    point["expect"]["authority_source"] = new
                else:
                    units = list(point.get("unit_sources") or ())
                    units[idx - (2 if has_auth else 1)] = new
                    point["unit_sources"] = units
            elif kind == "conflict_defect":
                if idx == 0:
                    point["left_source"] = new
                elif idx == 1:
                    point["right_source"] = new
                else:
                    extras = list(point.get("extra_sources") or ())
                    extras[idx - 2] = new
                    point["extra_sources"] = extras
            else:
                sources = list(point.get("sources") or ())
                sources[idx] = new
                point["sources"] = sources
            replaced.append(old)
        else:
            if new not in _point_sources(point):
                if kind == "target_defect":
                    point["unit_sources"] = [*point.get("unit_sources", ()), new]
                elif kind == "conflict_defect":
                    point["extra_sources"] = [*point.get("extra_sources", ()), new]
                else:
                    point["sources"] = [*point.get("sources", ()), new]
        history.append({**edit, "original_source": old})

    if scope := proof_data.get("scope"):
        for gap in scope.get("unread", ()):
            if gap["point_id"] in points and points[gap["point_id"]]["kind"] == "unread_gap":
                gap["sources"] = list(points[gap["point_id"]].get("sources") or ())

    active: list[dict[str, Any]] = []
    for relation in proof_data["relation_checks"]:
        point_id = relation["point_id"]
        point = points.get(point_id)
        for idx, side in enumerate(("left_source", "right_source")):
            if point and point["kind"] == "conflict_defect" and relation[side] == originals[point_id][idx]:
                relation[side] = point[side]
            active.append(relation[side])
    for outcome in proof_data["outcomes"]:
        if outcome["kind"] in {"met", "not_applicable"}:
            active.extend(outcome.get("witnesses", ()))
        else:
            point = outcome["defect" if outcome["kind"] == "violated" else "gap"]
            active.extend(_point_sources(point))
            if point["kind"] == "scope_defect":
                for gap in point["scope"].get("unread", ()):
                    active.extend(gap.get("sources", ()))
    if scope := proof_data.get("scope"):
        for gap in scope.get("unread", ()):
            active.extend(gap.get("sources", ()))

    def prune_searched(scope_obj: dict[str, Any] | None) -> None:
        if scope_obj and "searched_sources" in scope_obj:
            scope_obj["searched_sources"] = [source for source in scope_obj["searched_sources"] if source not in replaced or source in active]

    prune_searched(proof_data.get("scope"))
    for outcome in proof_data["outcomes"]:
        if outcome["kind"] == "violated" and outcome["defect"]["kind"] == "scope_defect":
            prune_searched(outcome["defect"].get("scope"))

    try:
        return ClauseProof.model_validate(proof_data), history
    except ValidationError as exc:
        message = exc.errors(include_input=False)[0]["msg"].removeprefix("Value error, ")
        raise ValueError(message or "point_evidence_not_supported") from exc


def _protected_reason(finding: Mapping[str, Any]) -> str | None:
    if (raw_proof := finding.get("proof")) is not None:
        try:
            proof = ClauseProof.model_validate(raw_proof)
        except ValidationError:
            return "independent_points_require_scoped_review"
        defects = [outcome.defect for outcome in proof.outcomes if isinstance(outcome, Violated)]
        gaps = [outcome.gap for outcome in proof.outcomes if isinstance(outcome, Undetermined)]
        if proof.scope is not None:
            gaps.extend(gap for gap in proof.scope.unread if gap not in gaps)
        if len(defects) + len(gaps) >= 2:
            return "independent_points_require_scoped_review"
        if any(isinstance(gap, (RuleGap, BlockedGap)) for gap in gaps):
            return "unresolved_obligations"
    if any(finding.get(key) for key in ("clarifications", "fact_questions", "fact_evaluation")):
        return "unresolved_obligations"
    return None


def _check_proof_sources(proof: ClauseProof, reader: OriginalReader, allowed_versions: frozenset[str], *, retained: tuple[EvidenceSource, ...] = ()) -> str | None:
    cited = proof.cited_sources()
    if not cited:
        return "evidence_missing"
    if len(set(cited).difference(retained)) > MAX_EVIDENCE:
        return "too_many_sources"
    unread_locations = proof.unread_locations()
    placeholders = proof.placeholder_counterexamples()
    blank_sources = {point.source for point in proof.proof_points() if isinstance(point, TargetDefect) and not point.source.excerpt.strip()}
    for source in cited:
        version = source.file_version_id
        if version not in allowed_versions:
            return "file_not_in_round"
        if source.source_sha256 is not None and source.source_sha256 != reader.inputs[version].sha256:
            return "source_digest_mismatch"
        locator = _typed_locator(source.locator.model_dump(mode="json"))
        if locator is None:
            return "locator_invalid"
        if source in unread_locations:
            if not reader.locator_exists(version, source.locator):
                return "locator_not_in_original"
            continue
        if source.kind == "visual":
            if not source.excerpt.strip():
                return "evidence_missing"
            file_kind = _suffix(reader.inputs[version].filename)
            if file_kind in _IMAGES:
                if locator != {"kind": "pdf_page", "page": 1}:
                    return "locator_invalid"
            elif file_kind != "pdf" or locator["kind"] != "pdf_page" or not reader.text_at(version, locator):
                return "visual_needs_image_or_text_page"
            continue
        if isinstance(source.locator, ExcelRange) and not source.excerpt:
            if not reader.text_window(version, source.locator):
                return "locator_not_in_original"
            continue
        try:
            original = reader.text_at(version, locator, verbatim=True)
        except Exception:
            return "original_unreadable"
        if original is None:
            if source in placeholders and reader.excel_error(version, source.locator) == source.excerpt:
                continue
            return "locator_not_in_original"
        if locator["kind"] == "pdf_page" and not _normalize(original):
            return "scanned_page"
        if source not in blank_sources and not source.excerpt.strip() and locator["kind"] != "xlsx_range":
            return "evidence_missing"
    return None


def check_review(
    review: DeepReview,
    *,
    target: FrozenTarget,
    program: Mapping[str, Mapping[str, Any]],
    reader: OriginalReader,
    unavailable: frozenset[str],
    send_delta: bool = False,
) -> list[dict[str, Any]]:
    """One record per program clause. Raises ValueError when the clause set differs."""
    by_clause = {item.clause_id: item for item in review.reviews}
    if review.file_version_id != target.file_version_id or len(by_clause) != len(review.reviews) or set(by_clause) != set(program):
        missing, extra = sorted(set(program) - set(by_clause)), sorted(set(by_clause) - set(program))
        raise ValueError(f"条款集合与程序结论不一致：缺少 {missing[:20]}，多出 {extra[:20]}，或文件 ID / 条款重复")
    records = []
    snapshot_digest = reader.snapshot.input_digest
    rules_by_id = {str(rule["id"]): str(rule.get("rule_to_check") or "") for rule in target.rules.get("rules", ()) if isinstance(rule, Mapping) and "id" in rule}
    allowed_versions = frozenset(reader.inputs) - unavailable

    for clause, finding in program.items():
        item = by_clause[clause]
        record: dict[str, Any] = {"clause_id": clause, "program_status": finding["status"], "reason": item.reason.strip()}
        if item.decision == "amend_evidence":
            try:
                if item.outcomes or item.scope is not None:
                    raise ValueError("point_edit_cannot_change_verdict")
                if item.base_receipt != _receipt(finding, snapshot_digest):
                    raise ValueError("stale_baseline")
                for edit, old, citation in _source_edits(finding, item.patches, reader.snapshot):
                    _, error = check_evidence(citation, reader, unavailable, verbatim=True)
                    if error:
                        raise ValueError(error)
                    if edit.action == "narrow_to_cell" and not reader.unique_operand_cell(citation.file_version_id, old["locator"], citation.locator["cell"], edit.excerpt):
                        raise ValueError("operand_cell_not_unique")
                patch_dicts = [p.model_dump(exclude_none=True) for p in item.patches]
                if finding.get("proof") is not None:
                    baseline = ClauseProof.model_validate(finding["proof"])
                    patched, _ = _patched_proof(baseline, patch_dicts)
                    if source_error := _check_proof_sources(patched, reader, allowed_versions, retained=baseline.cited_sources()):
                        raise ValueError(source_error)
                    checked = ProofChecker.verify_clause_proof(
                        patched, target_version=target.file_version_id, allowed_versions=allowed_versions, rule_text=rules_by_id.get(clause, ""), text_reader=reader
                    )
                    if not checked.ok:
                        raise ValueError(checked.errors[0])
            except ValueError as exc:
                records.append({**record, "decision": "rejected", "proposed_status": None, "rejection": str(exc)})
                continue
            records.append({**record, "decision": "amended", "base_receipt": item.base_receipt, "patches": patch_dicts})
            continue
        if item.decision == "confirmed":
            if item.patches or item.base_receipt is not None:
                records.append({**record, "decision": "rejected", "proposed_status": None, "rejection": "unexpected_point_edit"})
            elif item.outcomes or item.scope is not None:
                records.append({**record, "decision": "rejected", "proposed_status": None, "rejection": "confirmation_cannot_amend"})
            else:
                records.append({**record, "decision": "confirmed"})
            continue

        proof = ClauseProof(outcomes=tuple(item.outcomes), scope=item.scope)
        proposed_status = None if proof.status == "ERR" else proof.status
        problem: str | None
        if item.patches or item.base_receipt is not None:
            problem = "unexpected_point_edit"
        elif not item.outcomes or proof.status == "ERR":
            problem = "outcomes_missing"
        elif proof.status == finding["status"]:
            problem = "point_edit_required"
        elif reason := _protected_reason(finding):
            problem = reason
        else:
            baseline = ClauseProof.model_validate(finding["proof"]) if finding.get("proof") is not None else ClauseProof(outcomes=())
            submitted = proof
            if proof.scope is not None and baseline.scope is not None:
                # A saved correction includes the program's original search receipt. Only new citations are review evidence.
                fresh = tuple(s for s in proof.scope.searched_sources if s not in baseline.scope.searched_sources)
                submitted = proof.model_copy(update={"scope": proof.scope.model_copy(update={"searched_sources": fresh})})
            # A reviewer only supplies the changed cells. Reuse successful witnesses of other
            # frozen checks, then verify the entire set again against the same originals.
            slots = {c.location_key for c in baseline.target_checks}
            retained = tuple(s for o in baseline.outcomes if isinstance(o, (Met, NotApplicable)) for s in o.witnesses if s.location_key in slots)
            problem = _check_proof_sources(submitted, reader, allowed_versions, retained=retained)
            if problem is None and baseline.target_checks and proof.status == "PASS":
                supplied = {s.location_key for s in submitted.cited_sources()}
                outcomes = list(proof.outcomes)
                for prior in baseline.outcomes:
                    if isinstance(prior, (Met, NotApplicable)):
                        # Keep the original headings and unit labels as well as unchanged cell values.
                        kept = tuple(s for s in prior.witnesses if s.location_key not in supplied)
                        if kept:
                            outcomes.append(prior.model_copy(update={"witnesses": kept}))
                proof = proof.model_copy(update={"outcomes": tuple(outcomes)})
            if problem is None:
                # A correction may add witnesses, but only the host supplies the original model readings.
                proof = proof.model_copy(
                    update={
                        "image_readings": baseline.image_readings,
                        "text_readings": baseline.text_readings,
                        "optical_fields": baseline.optical_fields,
                        "diagram_pages": baseline.diagram_pages,
                    }
                )
                checked = ProofChecker.verify_clause_proof(
                    proof,
                    target_version=target.file_version_id,
                    allowed_versions=allowed_versions,
                    rule_text=rules_by_id.get(clause, ""),
                    text_reader=reader,
                    review_of=baseline,
                )
                if checked.ok and checked.proof is not None:
                    effective = submitted if send_delta else checked.proof
                    records.append({**record, "decision": "corrected", "status": checked.proof.status, "proof": effective.model_dump(mode="json")})
                    continue
                else:
                    problem = checked.errors[0]
        records.append({**record, "decision": "rejected", "proposed_status": proposed_status, "rejection": problem})
    return records


def _safe_name(index: int, filename: str) -> str:
    stem = re.sub(r"[\\/\x00-\x1f]", "_", Path(filename).name)[:120] or "file"
    return f"{index:02d}-{stem}"


def stage_review(
    stage: Path,
    snapshot: ExecutionSnapshot,
    sources: Mapping[str, bytes],
    target: FrozenTarget,
    program: Mapping[str, Mapping[str, Any]],
    unavailable: frozenset[str],
    feedback: str | None = None,
) -> str:
    """Write Pi's read-only inputs and return the prompt."""
    files = stage / "files"
    files.mkdir(parents=True)
    listed = []
    for index, item in enumerate(snapshot.inputs):
        entry: dict[str, Any] = {
            "file_version_id": item.file_version_id,
            "filename": item.filename,
            "role": "本次审核目标" if item.file_version_id == target.file_version_id else ("同批其他待审文件" if item.role == "target" else "参考文件"),
            "document_type": item.document_type or "",
        }
        if item.file_version_id in unavailable:
            entry["path"] = None
            entry["unavailable"] = "原件本次不可用"
        else:
            path = files / _safe_name(index, item.filename)
            path.write_bytes(sources[item.file_version_id])
            path.chmod(0o400)
            entry["path"] = str(path.relative_to(stage))
        listed.append(entry)
    rules = target.to_dict()
    (stage / "files.json").write_text(json.dumps(listed, ensure_ascii=False, indent=1), encoding="utf-8")
    (stage / "rules.json").write_text(json.dumps({"rules": rules["rules"].get("rules", []), "appendix": rules["appendix"]}, ensure_ascii=False, indent=1), encoding="utf-8")
    snapshot_digest = snapshot.input_digest
    (stage / "program-results.json").write_text(json.dumps([_program_view(clause, finding, snapshot_digest) for clause, finding in program.items()], ensure_ascii=False, indent=1), encoding="utf-8")
    target_entry = next(item for item in listed if item["file_version_id"] == target.file_version_id)
    lines = [
        "本次任务：深度复核。按 AGENTS.md 逐条复核程序结论，结果写入 execution.json。",
        f"目标文件：{target_entry['filename']}（file_version_id={target.file_version_id}，路径 {target_entry['path']}）。",
        "输入：files.json（同批全部文件与路径）、rules.json（本次冻结条款与已确认附录）、program-results.json（程序对每条的结论、证据、诊断）。",
        f"program-results.json 共 {len(program)} 条，execution.json 的 reviews 必须恰好覆盖这些 clause_id，每条一项。",
    ]
    if feedback:
        lines.append("上一次提交没有通过宿主校验：" + feedback + "。请修正后重新写入完整的 execution.json。")
    return "\n".join(lines)


def _program_view(clause: str, finding: Mapping[str, Any], snapshot_digest: str) -> dict[str, Any]:
    keep = ("status", "suggestions", "evidence", "checks_performed", "assertions_performed", "scope", "empty_scope_basis", "clarifications", "fact_questions", "severity", "proof")
    view = {"clause_id": clause, **{key: finding[key] for key in keep if finding.get(key) not in (None, "", [], {})}}
    if (raw_proof := finding.get("proof")) is not None:
        with_receipt = False
        try:
            with_receipt = bool(ClauseProof.model_validate(raw_proof).proof_points())
        except ValidationError:
            with_receipt = False
        if with_receipt:
            view["base_receipt"] = _receipt(finding, snapshot_digest)
    return view


def review_targets(
    snapshot: ExecutionSnapshot,
    sources: Mapping[str, bytes],
    programs: Mapping[str, Mapping[str, bytes]],
    findings: Sequence[Mapping[str, Any]],
    *,
    runner_for: Callable[[str], Any],
    work: Path,
    unavailable: frozenset[str],
    review_seconds: int,
    concurrency: int = 1,
    on_task: Callable[[int], None] = lambda _index: None,
) -> dict[str, dict[str, Any]]:
    """Review every target, ``concurrency`` at a time in order, each one a task of ``review_seconds`` from its own start;
    one target's failure never stops the others.

    ``runner_for(file_version_id)`` gives the runner for one file. The originals of the round are read by one reader.
    ``on_task(index)`` reports each task as it starts, one call at a time.
    """
    reported = threading.Lock()

    def started(index: int) -> None:
        with reported:
            on_task(index)

    with tempfile.TemporaryDirectory(prefix="ppap-deep-originals-") as scratch:
        reader = OriginalReader(snapshot, sources, Path(scratch))
        review = lambda index: _review_target(  # noqa: E731
            index, snapshot, sources, programs, findings, runner_for=runner_for, reader=reader, work=work, unavailable=unavailable, review_seconds=review_seconds, started=started
        )
        with ThreadPoolExecutor(max_workers=max(1, concurrency), thread_name_prefix="deep-review") as pool:
            states = list(pool.map(review, range(len(snapshot.targets))))
    return {target.file_version_id: state for target, state in zip(snapshot.targets, states, strict=True)}


def _review_target(
    index: int,
    snapshot: ExecutionSnapshot,
    sources: Mapping[str, bytes],
    programs: Mapping[str, Mapping[str, bytes]],
    findings: Sequence[Mapping[str, Any]],
    *,
    runner_for: Callable[[str], Any],
    reader: OriginalReader,
    work: Path,
    unavailable: frozenset[str],
    review_seconds: int,
    started: Callable[[int], None],
) -> dict[str, Any]:
    from agent.execution.guest_model import ModelProtocolError

    target = snapshot.targets[index]
    started(index)
    program = {str(item["clause_id"]): item for item in findings if item["file_version_id"] == target.file_version_id}
    if target.file_version_id in unavailable:
        return {"state": "degraded", "reason": "deep_input_missing"}
    if not target.binding.entrypoints:
        return {"state": "not_applicable"}
    if not program:
        return {"state": "degraded", "reason": "deep_input_missing"}
    began = time.monotonic()
    # Live steps name the file they belong to.
    runner = runner_for(target.file_version_id)
    deadline = began + review_seconds
    feedback: str | None = None
    state: dict[str, Any] = {"state": "degraded", "reason": "deep_review_failed"}
    for attempt in range(REVIEW_ATTEMPTS):
        if time.monotonic() >= deadline:
            state = {"state": "degraded", "reason": "deep_timeout"}
            break
        stage = work / f"review-{index}-{attempt}"
        stage.mkdir(parents=True)
        prompt = stage_review(stage, snapshot, sources, target, program, unavailable, feedback)
        try:
            review = runner.run(stage, prompt, DeepReview, deadline)
            state = {"state": "completed", "reviews": check_review(review, target=target, program=program, reader=reader, unavailable=unavailable, send_delta=True)}
            break
        except (ValidationError, ValueError) as exc:
            # ModelProtocolError is a ValueError; a schema or clause-set problem gets one more try.
            feedback = str(exc)[:1500]
            timed_out = time.monotonic() >= deadline
            state = {
                "state": "degraded",
                "reason": "deep_timeout" if timed_out else ("deep_review_failed" if isinstance(exc, ModelProtocolError) else "deep_review_invalid"),
                "detail": f"{type(exc).__name__}: {exc}"[:300],
            }
        except TimeoutError as exc:
            state = {"state": "degraded", "reason": "deep_timeout", "detail": str(exc)[:300]}
            break
        except Exception as exc:
            state = {"state": "degraded", "reason": "deep_review_failed", "detail": f"{type(exc).__name__}: {exc}"[:300]}
            break
    state["usage"] = {"seconds": round(time.monotonic() - began, 1), "input_tokens": runner.input_tokens, "output_tokens": runner.output_tokens}
    return state


# ----------------------------------------------------------------- host side


def _evidence_format(filename: str) -> str | None:
    kind = _suffix(filename)
    return kind if kind in {"xlsx", "xls", "xlsm", "pdf", "docx", "doc", "png", "jpg", "jpeg", "webp", "txt", "md"} else None


def _host_record(raw: object, finding: Mapping[str, Any], target: FrozenTarget, reader: OriginalReader, unavailable: frozenset[str]) -> dict[str, Any]:
    """Re-check the guest record and its proof against the frozen rules and inputs."""
    if not isinstance(raw, dict) or raw.get("program_status") != finding["status"] or not isinstance(raw.get("reason"), str) or not raw["reason"].strip():
        raise ValueError("record")
    decision = raw.get("decision")
    base = {"clause_id": raw["clause_id"], "program_status": finding["status"], "reason": raw["reason"][:2000]}
    if decision == "confirmed" and set(raw) == {"clause_id", "decision", "program_status", "reason"}:
        return {**base, "decision": "confirmed"}
    if decision == "rejected" and set(raw) == {"clause_id", "decision", "program_status", "reason", "proposed_status", "rejection"}:
        return {**base, "decision": "rejected", "proposed_status": raw["proposed_status"], "rejection": str(raw["rejection"])[:100]}
    if decision == "amended" and set(raw) == {"clause_id", "decision", "program_status", "reason", "base_receipt", "patches"}:
        proposal = ClauseReview(clause_id=base["clause_id"], reason=base["reason"], decision="amend_evidence", base_receipt=raw["base_receipt"], patches=raw["patches"])
    elif decision == "corrected" and set(raw) == {"clause_id", "decision", "program_status", "reason", "status", "proof"}:
        proof = ClauseProof.model_validate(raw["proof"])
        if proof.status != raw["status"]:
            raise ValueError("record")
        proposal = ClauseReview(clause_id=base["clause_id"], reason=base["reason"], decision="corrected", outcomes=list(proof.outcomes), scope=proof.scope)
    else:
        raise ValueError("record")

    review = DeepReview(file_version_id=target.file_version_id, reviews=[proposal])
    (verified,) = check_review(review, target=target, program={proposal.clause_id: finding}, reader=reader, unavailable=unavailable)
    return verified


def _amended_item(finding: Mapping[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    """Apply only checked excerpt edits. Preserve source order (operand roles), other points,
    verdict, scope and obligations. The public receipt retains each original source."""
    patched, history = _patched_proof(ClauseProof.model_validate(finding["proof"]), record["patches"])
    record["patches"] = history
    evidence = finding["evidence"]
    return {
        **finding,
        "proof": patched.model_dump(mode="json"),
        "evidence": {**evidence, "sources": [source.model_dump(mode="json") for source in patched.cited_sources()]},
    }


def merge_reviews(
    snapshot: ExecutionSnapshot, result: dict[str, Any], raw: object, reader: OriginalReader, *, criteria: Mapping[str, Mapping[str, ClauseCriteria]] | None = None
) -> tuple[dict[str, Any], dict[str, dict[str, str]], dict[tuple[str, str], dict[str, Any]]]:
    """Apply checked corrections to the validated program result.

    Returns the merged result, applicable deep states and per-clause review records.
    A target with no bound clauses and an available original has no result to review.
    A target whose review output is malformed keeps its program result and is
    reported as not deep-reviewed.
    """
    from audit.checker_core import validate_results

    targets = {target.file_version_id: target for target in snapshot.targets}
    if not isinstance(raw, dict) or set(raw) != set(targets):
        raise ValueError("deep_output_invalid")
    filenames = {item.file_version_id: item.filename for item in snapshot.inputs}
    unavailable = frozenset(result.get("unavailable_sources", ()))
    states: dict[str, dict[str, str]] = {}
    records: dict[tuple[str, str], dict[str, Any]] = {}
    findings: list[dict[str, Any]] = []
    for version, target in targets.items():
        if not target.binding.entrypoints:
            # The host derives applicability from the frozen binding and validated availability, not the guest's state.
            if version in unavailable:
                states[version] = {"state": "degraded", "reason": "deep_input_missing"}
            continue
        program = [dict(item) for item in result["findings"] if item["file_version_id"] == version]
        state = raw[version]
        if isinstance(state, dict) and isinstance(state.get("usage"), dict):
            logger.info("deep_review_usage %s %s", version, json.dumps(state["usage"]))
        if isinstance(state, dict) and state.get("state") == "degraded" and state.get("reason") in DEGRADE_REASONS:
            if state.get("detail"):
                logger.warning("deep_review_degraded %s %s: %s", version, state["reason"], str(state["detail"])[:300])
            states[version] = {"state": "degraded", "reason": state["reason"]}
            findings.extend(program)
            continue
        try:
            if not isinstance(state, dict) or state.get("state") != "completed" or not isinstance(state.get("reviews"), list):
                raise ValueError("state")
            by_clause = {str(item["clause_id"]): item for item in program}
            reviews = state["reviews"]
            if any(not isinstance(item, dict) for item in reviews) or sorted(item["clause_id"] for item in reviews) != sorted(by_clause):
                raise ValueError("clauses")
            merged = []
            for item in reviews:
                finding = by_clause[item["clause_id"]]
                try:
                    record = _host_record(item, finding, target, reader, unavailable)
                except (ValueError, KeyError, TypeError):
                    if item.get("decision") not in {"corrected", "amended"} or item.get("program_status") != finding["status"]:
                        raise
                    record = {
                        "clause_id": item["clause_id"],
                        "program_status": finding["status"],
                        "decision": "rejected",
                        "proposed_status": None,
                        "reason": "订正未通过核验",
                        "rejection": "invalid_proof",
                    }
                if record["decision"] == "corrected":
                    if _evidence_format(filenames[version]) is None:
                        record = {key: record[key] for key in ("clause_id", "program_status", "reason")} | {"decision": "rejected", "proposed_status": record["status"], "rejection": "evidence_format"}
                    else:
                        if finding["status"] != "ERR":
                            record["program_reason"] = finding["suggestions"]
                        finding = {key: finding[key] for key in ("clause_id", "classification", "item", "priority")} | {"proof": record["proof"]}
                elif record["decision"] == "amended":
                    finding = _amended_item(finding, record)
                merged.append(finding)
                records[(version, record["clause_id"])] = {key: value for key, value in record.items() if key != "proof"}
            validated = validate_results(merged, target=target, inputs=snapshot.inputs, text_reader=reader, clause_field_criteria=criteria.get(version) if criteria else None)
            for row in validated["findings"]:
                key = (version, row["clause_id"])
                receipt = records[key]
                if receipt["decision"] in {"corrected", "amended"} and row["status"] != receipt.get("status", receipt["program_status"]):
                    records[key] = {k: receipt[k] for k in ("clause_id", "program_status", "reason")} | {"decision": "rejected", "proposed_status": receipt.get("status"), "rejection": "invalid_proof"}
                    row = by_clause[row["clause_id"]]
                findings.append(row)
            states[version] = {"state": "completed"}
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning("deep_review_invalid %s: %s", version, str(exc)[:200])
            for clause in [key for key in records if key[0] == version]:
                records.pop(clause)
            states[version] = {"state": "degraded", "reason": "deep_review_invalid"}
            findings.extend(program)
    return {**result, "findings": findings}, states, records
