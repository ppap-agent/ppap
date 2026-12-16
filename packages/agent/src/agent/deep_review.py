"""Deep review: after the Suite programs ran, Pi checks each clause result against the originals.

Pi confirms a result, amends evidence, or quotes observations at frozen checkpoints. The guest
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
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from audit.checker_core import ExecutionSnapshot, FrozenTarget, PairObservation, ProofChecker, ScalarObservation, proof_text_reader, review_checkpoints, review_observations, scalar_location
from audit.clauses import ClauseReadError, UnreadableOriginal, inspect_original, inspection_kind
from audit.models import Artifact, EvidenceSource, ExcelCell, ExcelRange, Locator, coerce_locator, public_locator
from audit.proofs import (
    BlockedGap,
    BoundObligation,
    ClauseProof,
    ImageReading,
    RuleGap,
    TableHeader,
    TargetDefect,
    UnreadGap,
)
from audit.tools.survey import InterruptedSurvey
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from agent.execution.checkpoints import Steps
from agent.execution.guest_model import InvalidModelArtifact, ModelProtocolError
from agent.execution.secure_files import OriginalFiles

if TYPE_CHECKING:
    from audit.contracts import GroupContextInput
    from documents.original import Original

logger = logging.getLogger(__name__)

Decision = Literal["confirmed", "corrected", "amend_evidence"]
# Why one target was not deep-reviewed; it keeps its program result.
DEGRADE_REASONS = frozenset({"deep_timeout", "deep_review_failed", "deep_review_invalid", "deep_input_missing"})
_REVIEW_DETAILS = ("ModelProtocolError", "InvalidModelArtifact", "ValueError", "ValidationError", *(f"pi_{reason}" for reason in ModelProtocolError.STOP_REASONS))
REVIEW_ATTEMPTS = 2
MAX_EVIDENCE = 12
_IMAGES = frozenset({"png", "jpg", "jpeg", "webp"})
# Review structural citations use the same original coordinates as the program.
_REVIEW_LOCATOR_KINDS = frozenset({"xlsx_cell", "xlsx_range", "pdf_page", "pdf_cell", "docx_paragraph", "docx_cell"})


class PointEdit(BaseModel):
    """The program owns the point, source role and frozen locator. Pi proposes only a verbatim excerpt."""

    model_config = ConfigDict(extra="forbid", strict=True)
    point_id: str = Field(min_length=1)
    source_index: int = Field(ge=0)
    action: Literal["replace_excerpt", "add_excerpt", "narrow_to_cell"]
    cell: str | None = None
    excerpt: str = Field(min_length=1, max_length=500)


class DiscoveredSource(Artifact):
    """A spot to recheck. Only the frozen plan can establish its role and relevance."""

    file_version_id: str = Field(min_length=1)
    locator: ExcelCell
    excerpt: str = Field(min_length=1, max_length=500)


class ClauseReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    clause_id: str = Field(min_length=1, max_length=256)
    decision: Decision
    base_receipt: str | None = None
    patches: list[PointEdit] = Field(default_factory=list)
    reason: str = Field(min_length=1, max_length=2000)
    discovery: DiscoveredSource | None = None
    observations: list[ScalarObservation | PairObservation] = Field(default_factory=list, max_length=MAX_EVIDENCE)


class DeepReview(BaseModel):
    """What Pi writes to execution.json for one target."""

    model_config = ConfigDict(extra="forbid")

    file_version_id: str = Field(min_length=1, max_length=128)
    reviews: list[ClauseReview] = Field(max_length=512)

    @field_validator("reviews", mode="before")
    @classmethod
    def isolate_invalid_proposals(cls, rows: Any) -> Any:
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
                parsed.append(ClauseReview(clause_id=row["clause_id"], decision="corrected", reason="原件读数格式无效"))
        return parsed


# ---------------------------------------------------------------- guest side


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
        # One cache per frozen input set. Guest and host always read independently.
        self._cell_text = lru_cache(maxsize=4096)(self._read)
        self._lock = threading.Lock()

    def _stage(self, version: str) -> None:
        if version not in self._paths and version in self._sources:
            if isinstance(self._sources, OriginalFiles) and self._sources.names[version].suffix == Path(self.inputs[version].filename).suffix.lower():
                self._paths[version] = self._sources.names[version]
                return
            path = self._directory / f"{len(self._paths)}-original.{_suffix(self.inputs[version].filename) or 'bin'}"
            path.write_bytes(self._sources[version])
            self._paths[version] = path

    def search_inputs(self, version: str) -> tuple[Original, GroupContextInput]:
        from agent.execution.audit_runtime import original_group

        with self._lock:
            for identity in self.inputs:
                self._stage(identity)
            return self._read.original(version), original_group(self.snapshot, self._paths, self._audit_at)

    def inspect(
        self,
        version: str,
        plan: BoundObligation,
        rule: str,
        baseline: ClauseProof,
        additions: tuple[ImageReading | TableHeader, ...] | None = None,
    ) -> ClauseProof | None:
        """Native document access stays exclusive, including PDF views of spreadsheets."""
        inputs = self.search_inputs(version)
        with self._lock:
            return inspect_original(plan, *inputs, rule, baseline, additions)

    @contextmanager
    def vision_wait(self) -> Iterator[None]:
        """Only detached image bytes are in use during this request."""
        self._lock.release()
        try:
            yield
        finally:
            self._lock.acquire()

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
                if isinstance(locator, ExcelCell):
                    return self._cell_text(version, locator)
                return self._read(version, locator)
            except ValueError:
                return None

    def unique_operand_cell(self, version: str, area: Mapping[str, Any], cell: str, operand: str) -> bool:
        """Narrow a frozen range only if the whole range is readable and exactly one cell contains the operand."""
        values = self(version, coerce_locator(area))
        return values is not None and values.split("\0").count(operand) == 1 and self(version, ExcelCell(sheet=area["sheet"], cell=cell)) == operand


def _typed_locator(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in _REVIEW_LOCATOR_KINDS:
        return None
    if raw.get("region") is not None and (not isinstance(raw["region"], (list, tuple)) or None in raw["region"]):
        return None
    return public_locator(dict(raw))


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


def _check_source_edits(finding: Mapping[str, Any], patches: Sequence[PointEdit], reader: OriginalReader, allowed_versions: frozenset[str]) -> ClauseProof:
    """Check each verbatim excerpt at its frozen point before applying the edits."""
    try:
        baseline = ClauseProof.model_validate(finding.get("proof"))
    except ValidationError as exc:
        raise ValueError("point_missing_or_ambiguous") from exc
    points = [point.model_dump(mode="json") for point in baseline.proof_points()]
    indexed = {p["point_id"]: p for p in points}
    if len(indexed) != len(points) or not patches:
        raise ValueError("point_missing_or_ambiguous")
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
        version = old["file_version_id"]
        digest = old.get("source_sha256")
        if version not in reader.inputs or digest is not None and digest != reader.inputs[version].sha256 or _typed_locator(location) is None:
            raise ValueError("point_source_not_verifiable")
        if patch.action == "narrow_to_cell":
            operand = _point_operand(point, patch.source_index)
            if operand is None or patch.excerpt != operand:
                raise ValueError("point_evidence_not_supported")
            location = _narrowed(location, patch.cell)
        elif patch.cell is not None:
            raise ValueError("unexpected_point_location")
        elif not patch.excerpt.strip() or patch.excerpt == old.get("excerpt"):
            raise ValueError("point_evidence_unchanged")
        elif not _supports_source_edit(point, patch, old, location):
            raise ValueError("point_evidence_not_supported")
        if version not in allowed_versions:
            raise ValueError("file_not_in_round")
        try:
            original = reader(version, coerce_locator(location))
        except Exception as exc:
            raise ValueError("original_unreadable") from exc
        if original is None:
            raise ValueError("locator_not_in_original")
        if location["kind"] == "pdf_page" and not original.strip():
            raise ValueError("scanned_page")
        if "\0" in patch.excerpt or patch.excerpt not in original:
            raise ValueError("excerpt_not_in_original")
        if patch.action == "narrow_to_cell" and not reader.unique_operand_cell(version, old["locator"], location["cell"], patch.excerpt):
            raise ValueError("operand_cell_not_unique")
    return baseline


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


def _unread_point_ids(proof: ClauseProof) -> set[str]:
    return {p.point_id for p in proof.proof_points() if isinstance(p, UnreadGap)} | {g.point_id for g in (proof.scope.unread if proof.scope else ())}


def _protected_reason(finding: Mapping[str, Any], observations: Sequence[ScalarObservation | PairObservation] = ()) -> str | None:
    if any(finding.get(key) for key in ("clarifications", "fact_questions", "fact_evaluation")):
        return "unresolved_obligations"
    if (raw_proof := finding.get("proof")) is not None:
        try:
            proof = ClauseProof.model_validate(raw_proof)
        except ValidationError:
            return "independent_points_require_scoped_review"
        points = proof.proof_points()
        if any(isinstance(point, (RuleGap, BlockedGap)) for point in points):
            return "unresolved_obligations"
        if len(points) >= 2:
            targets, relations = review_checkpoints(proof)
            registered = targets.keys() ^ relations.keys()
            obs_ids = {obs.point_id for obs in observations}
            if not obs_ids or not (obs_ids <= registered):
                return "independent_points_require_scoped_review"
            defect_ids = {p.point_id for p in points if not isinstance(p, (UnreadGap, RuleGap, BlockedGap))}
            if (obs_ids & defect_ids) and not (defect_ids <= obs_ids):
                return "independent_points_require_scoped_review"
    return None


def _check_proof_sources(proof: ClauseProof, reader: OriginalReader, allowed_versions: frozenset[str], *, retained: tuple[EvidenceSource, ...] = ()) -> str | None:
    cited = proof.cited_sources()
    if not cited:
        return "evidence_missing"
    if len(set(cited).difference(retained)) > MAX_EVIDENCE:
        return "too_many_sources"
    unread_locations = proof.unread_locations()
    error_sources = proof.displayed_error_sources()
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
            elif file_kind != "pdf" or locator["kind"] != "pdf_page" or not (reader(version, source.locator) or "").strip():
                return "visual_needs_image_or_text_page"
            continue
        if isinstance(source.locator, ExcelRange) and not source.excerpt:
            if not reader.text_window(version, source.locator):
                return "locator_not_in_original"
            continue
        try:
            original = reader(version, source.locator)
        except Exception:
            return "original_unreadable"
        if original is None:
            if source in error_sources and reader.excel_error(version, source.locator) == source.excerpt:
                continue
            return "locator_not_in_original"
        if locator["kind"] == "pdf_page" and not original.strip():
            return "scanned_page"
        if source not in blank_sources and not source.excerpt.strip() and locator["kind"] != "xlsx_range":
            return "evidence_missing"
    return None


_READ_FAILURES = (OSError, ClauseReadError, UnreadableOriginal)


def _inspection_failure(record: Mapping[str, Any], error: Exception, *, deadline: float | None = None) -> dict[str, Any]:
    """Keep the original finding and all independent corrections. Never log document text."""
    cause: BaseException = error
    code = getattr(cause, "code", "")
    while cause.__cause__ is not None:
        cause = cause.__cause__
        code = code or getattr(cause, "code", "")
    timed_out = isinstance(cause, TimeoutError) or code in ("timeout", "conversion_timeout") or (deadline is not None and time.monotonic() >= deadline)
    failure = "inspection_timeout" if timed_out else "inspection_failed"
    reason = {"invalid_output": "补读结果不符合字段要求", "provider_status": "补读服务返回错误", "request_failed": "补读请求失败"}.get(code, "补读失败")
    logger.warning("deep_%s %s %s", failure, record["clause_id"], type(cause).__name__)
    return {
        "clause_id": record["clause_id"],
        "program_status": record["program_status"],
        "decision": "rejected",
        "proposed_status": None,
        "rejection": failure,
        "reason": "补读超时，保留初审。" if timed_out else f"{reason}，保留初审。",
    }


def check_review(
    review: DeepReview,
    *,
    target: FrozenTarget,
    program: Mapping[str, Mapping[str, Any]],
    reader: OriginalReader,
    unavailable: frozenset[str],
    send_delta: bool = False,
    criteria: Mapping[str, BoundObligation] | None = None,
    table_reads: dict[str, ClauseProof | None] | None = None,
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

    def check_clause(clause: str, finding: Mapping[str, Any]) -> dict[str, Any]:
        item = by_clause[clause]
        record: dict[str, Any] = {"clause_id": clause, "program_status": finding["status"], "reason": item.reason.strip()}
        if item.discovery is not None:
            try:
                if item.decision != "corrected" or item.patches or item.observations or item.base_receipt is not None:
                    raise ValueError("mixed_observations")
                site = item.discovery
                if site.file_version_id not in allowed_versions or not finding.get("proof") or criteria is None or clause not in criteria:
                    raise ValueError("unbound_review_obligation")
                raw = reader(site.file_version_id, site.locator)
                if site.excerpt != raw:
                    raise ValueError("excerpt_mismatch")
                prior = ClauseProof.model_validate(finding["proof"])
                if prior.fact_questions or prior.fact_evaluation is not None:
                    raise ValueError("unresolved_obligations")
                plan = criteria[clause]
                if inspection_kind(plan, prior, reader.inputs[target.file_version_id].filename) != "table":
                    raise ValueError("unsupported_discovery")
                fresh = reader.inspect(target.file_version_id, plan, rules_by_id[clause], prior)
                if table_reads is not None:
                    table_reads[clause] = fresh
                if fresh is None:
                    raise ValueError("no_new_evidence")
                new_sites = set(fresh.cited_sources()).difference(prior.cited_sources())
                if not any(source.kind == "structure" and source.file_version_id == site.file_version_id and source.locator == site.locator and source.excerpt == site.excerpt for source in new_sites):
                    raise ValueError("irrelevant_discovery")
                record.update(decision="corrected", discovery=site.model_dump(mode="json"), reason=fresh.derive_reason()[:2000])
                if not send_delta:
                    record.update(status=fresh.status, proof=fresh.model_dump(mode="json"))
            except (ValueError, KeyError) as exc:
                record.update(decision="rejected", proposed_status=None, rejection=str(exc) if type(exc) is ValueError else "invalid_discovery")
            return record
        if item.decision == "amend_evidence":
            try:
                if item.observations:
                    raise ValueError("point_edit_cannot_change_verdict")
                if item.base_receipt != _receipt(finding, snapshot_digest):
                    raise ValueError("stale_baseline")
                baseline = _check_source_edits(finding, item.patches, reader, allowed_versions)
                patch_dicts = [p.model_dump(exclude_none=True) for p in item.patches]
                patched, _ = _patched_proof(baseline, patch_dicts)
                if source_error := _check_proof_sources(patched, reader, allowed_versions, retained=baseline.cited_sources()):
                    raise ValueError(source_error)
                checked = ProofChecker.check_evidence(patched, target_version=target.file_version_id, allowed_versions=allowed_versions, rule_text=rules_by_id.get(clause, ""), text_reader=reader)
                if not checked.ok:
                    raise ValueError(checked.errors[0])
            except ValueError as exc:
                return {**record, "decision": "rejected", "proposed_status": None, "rejection": str(exc)}
            return {**record, "decision": "amended", "base_receipt": item.base_receipt, "patches": patch_dicts}
        if item.decision == "confirmed":
            if item.patches or item.base_receipt is not None:
                return {**record, "decision": "rejected", "proposed_status": None, "rejection": "unexpected_point_edit"}
            elif item.observations:
                return {**record, "decision": "rejected", "proposed_status": None, "rejection": "confirmation_cannot_amend"}
            return {**record, "decision": "confirmed"}

        proposed_status = None
        try:
            if item.patches or item.base_receipt is not None:
                raise ValueError("unexpected_point_edit")
            if not item.observations or finding.get("proof") is None:
                raise ValueError("observations_missing")
            if reason := _protected_reason(finding, item.observations):
                raise ValueError(reason)
            baseline = ClauseProof.model_validate(finding["proof"])
            proof = review_observations(baseline, item.observations, reader)
            proposed_status = proof.status
            closed_unread = bool(_unread_point_ids(baseline) - _unread_point_ids(proof)) or (baseline.scope is not None and proof.scope is not None and proof.scope.checked > baseline.scope.checked)
            if proposed_status == finding["status"] and not closed_unread:
                raise ValueError("point_edit_required")
            checked = ProofChecker.check_evidence(
                proof,
                target_version=target.file_version_id,
                allowed_versions=allowed_versions,
                rule_text=rules_by_id.get(clause, ""),
                text_reader=reader,
                review_of=baseline,
            )
            if not checked.ok or checked.proof is None:
                raise ValueError(checked.errors[0])
            result = {"observations": [o.model_dump(mode="json") for o in item.observations]} if send_delta else {"status": checked.proof.status, "proof": checked.proof.model_dump(mode="json")}
            return {**record, "decision": "corrected", **result}
        except ValueError as exc:
            return {**record, "decision": "rejected", "proposed_status": proposed_status, "rejection": "invalid_observation" if isinstance(exc, ValidationError) else str(exc)}

    for clause, finding in program.items():
        try:
            records.append(check_clause(clause, finding))
        except _READ_FAILURES as exc:
            records.append(_inspection_failure({"clause_id": clause, "program_status": finding["status"]}, exc))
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
    *,
    criteria: Mapping[str, BoundObligation],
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
            if isinstance(sources, OriginalFiles) and sources.staging:
                # Every review sees the entire read-only group without copying the
                # group into every concurrent task's private scratch directory.
                path.symlink_to(sources.names[item.file_version_id].absolute())
            else:
                path.write_bytes(sources[item.file_version_id])
                path.chmod(0o400)
            entry["path"] = str(path.relative_to(stage))
        listed.append(entry)
    rules = target.to_dict()
    (stage / "files.json").write_text(json.dumps(listed, ensure_ascii=False, indent=1), encoding="utf-8")
    (stage / "rules.json").write_text(json.dumps({"rules": rules["rules"].get("rules", []), "appendix": rules["appendix"]}, ensure_ascii=False, indent=1), encoding="utf-8")
    snapshot_digest = snapshot.input_digest
    target_entry = next(item for item in listed if item["file_version_id"] == target.file_version_id)
    views = []
    options: dict[str, dict[str, Any]] = {}
    shared: dict[UnreadGap, list[str]] = {}
    for clause, finding in program.items():
        view, actions, gaps = _program_view(clause, finding, snapshot_digest, criteria.get(clause), target_entry["filename"], unavailable)
        views.append(view)
        options[clause] = actions
        for gap in gaps:
            if gap.merge_scope != "clause" and gap.sources:
                shared.setdefault(gap, []).append(clause)
    # A common fact can be read once, but each clause still has its own predicate and receipt.
    plan = {
        "clauses": options,
        "shared_reads": [{"clauses": ids, "point_id": gap.point_id} for gap, ids in shared.items() if len(ids) > 1],
    }
    (stage / "review-plan.json").write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    (stage / "program-results.json").write_text(json.dumps(views, ensure_ascii=False), encoding="utf-8")
    lines = [
        "本次任务：深度复核。按 AGENTS.md 逐条复核程序结论，结果写入 execution.json。",
        f"目标文件：{target_entry['filename']}（file_version_id={target.file_version_id}，路径 {target_entry['path']}）。",
        "先读 review-plan.json。每条均可 confirmed。仅使用该条列出的补证方式和检查点。shared_reads 的同一事实只读一次，逐条按各自要求复核。",
        "files.json 是同批原件清单，rules.json 是冻结条文与附录。按 clause_id 提取 program-results.json 的说明和所需证据，勿反复输出整份证明。",
        f"execution.json 的 reviews 必须恰好覆盖所有 {len(program)} 个 clause_id，每条一项。每条最多提交 {MAX_EVIDENCE} 个已登记读数。",
    ]
    if feedback:
        lines.append("上一次提交没有通过宿主校验：" + feedback + "。请修正后重新写入完整的 execution.json。")
    return "\n".join(lines)


def _program_view(
    clause: str, finding: Mapping[str, Any], snapshot_digest: str, plan: BoundObligation | None, filename: str, unavailable: frozenset[str]
) -> tuple[dict[str, Any], dict[str, Any], tuple[UnreadGap, ...]]:
    """Expose the frozen program as evidence, with a much smaller index of permitted actions."""
    keep = ("status", "suggestions", "evidence", "checks_performed", "assertions_performed", "scope", "empty_scope_basis", "clarifications", "fact_questions", "severity", "proof")
    view = {"clause_id": clause, **{key: finding[key] for key in keep if finding.get(key) not in (None, "", [], {})}}
    actions: dict[str, Any] = {"status": finding["status"]}
    if not finding.get("proof"):
        return view, actions, ()
    try:
        proof = ClauseProof.model_validate(finding["proof"])
    except ValidationError:
        return view, actions, ()
    points = proof.proof_points()
    gaps = tuple(dict.fromkeys([p for p in points if isinstance(p, UnreadGap)] + list(proof.scope.unread if proof.scope else ())))
    if gaps:
        view["pending_unread_points"] = list(dict.fromkeys(g.point_id for g in gaps))
        actions["unread"] = len(gaps)
    if plan is not None and inspection_kind(plan, proof, filename) == "table":
        actions["discovery"] = True
    if not any(finding.get(key) for key in ("clarifications", "fact_questions", "fact_evaluation")) and not any(isinstance(p, (RuleGap, BlockedGap)) for p in points):
        scalar, pairs = review_checkpoints(proof)
        # A partial correction must not drop an unrelated defect. Do not offer
        # individual replacements for a set that needs to be reviewed together.
        defects = {p.point_id for p in points if not isinstance(p, UnreadGap)}
        singles = {key for key, c in scalar.items() if c.source_kind == "structure" and scalar_location(c.locator) and c.file_version_id not in unavailable}
        double = {key for key, c in pairs.items() if all(site.kind == "structure" and site.file_version_id not in unavailable for _, site, _ in c.operands())}
        allowed = (singles - pairs.keys()) | (double - scalar.keys())
        if len(points) > 1 and (not defects <= allowed or len(defects) > MAX_EVIDENCE):
            allowed -= defects
        if allowed:
            actions["observations"] = {key: ("scalar" if key in singles else "pair") for key in sorted(allowed)}
            if len(defects) > 1 and defects <= allowed:
                actions["together"] = sorted(defects)
    # Empty signature areas and other structural ranges do not have a quote
    # to extend. Only a fixed comparison operand permits a narrower location.
    cited = {json.dumps(site, sort_keys=True) for site in (finding.get("evidence") or {}).get("sources") or ()}
    editable: dict[str, list[int]] = {}
    for point in points:
        data = point.model_dump(mode="json")
        indices = [
            i
            for i, site in enumerate(_point_sources(data))
            if site["kind"] == "structure"
            and site["file_version_id"] not in unavailable
            and _typed_locator(site["locator"]) is not None
            and (site["excerpt"].strip() or (site["locator"]["kind"] in {"xlsx_cell", "xlsx_range"} and _point_operand(data, i)))
            and json.dumps(site, sort_keys=True) in cited
        ]
        if indices:
            editable[point.point_id] = indices
    if editable:
        actions["amend_evidence"] = editable
        view["base_receipt"] = _receipt(finding, snapshot_digest)
    return view, actions, gaps


def review_targets(
    snapshot: ExecutionSnapshot,
    sources: Mapping[str, bytes],
    programs: Mapping[str, Mapping[str, bytes]],
    findings: Sequence[Mapping[str, Any]],
    *,
    runner_for: Callable[[str], Any],
    audit_at: datetime,
    work: Path,
    unavailable: frozenset[str],
    review_seconds: int,
    concurrency: int = 1,
    on_task: Callable[[int], None] = lambda _index: None,
    on_finished: Callable[[int], None] = lambda _index: None,
    steps: Steps | None = None,
) -> dict[str, dict[str, Any]]:
    """Review every target, ``concurrency`` at a time in order, each one a task of ``review_seconds`` from its own start;
    one target's failure never stops the others.

    ``runner_for(file_version_id)`` gives the runner for one file. The originals of the round are read by one reader.
    ``on_task(index)`` reports each task as it starts, one call at a time.
    """
    from agent.execution.audit_runtime import _host_criteria

    criteria = _host_criteria(snapshot, programs, audit_at)
    reported = threading.Lock()

    def started(index: int) -> None:
        with reported:
            on_task(index)

    with tempfile.TemporaryDirectory(prefix="ppap-deep-originals-") as scratch:
        reader = OriginalReader(snapshot, sources, Path(scratch), audit_at=audit_at)

        def review(index: int) -> dict[str, Any]:
            slot = f"review:{index}"
            if steps and (saved := steps.load(slot)) is not None:
                started(index)
                on_finished(index)
                return saved
            outcome = _review_target(
                index,
                snapshot,
                sources,
                criteria[snapshot.targets[index].file_version_id],
                findings,
                runner_for=runner_for,
                reader=reader,
                work=work,
                unavailable=unavailable,
                review_seconds=review_seconds,
                started=started,
            )
            if steps:
                steps.save(slot, outcome)
            on_finished(index)
            return outcome

        with ThreadPoolExecutor(max_workers=max(1, concurrency), thread_name_prefix="deep-review") as pool:
            states = list(pool.map(review, range(len(snapshot.targets))))
    return {target.file_version_id: state for target, state in zip(snapshot.targets, states, strict=True)}


def _inspect_originals(
    review: DeepReview,
    program: Mapping[str, Mapping[str, Any]],
    reader: OriginalReader,
    target: FrozenTarget,
    criteria: Mapping[str, BoundObligation],
    unavailable: frozenset[str],
    runner: Any,
    deadline: float,
) -> list[dict[str, Any]]:
    """Look for missed objects even on decided reports. Only unresolved visual gaps need model access."""
    from audit.engine.runtime import bind_clause_deadline, bind_runtime

    from agent.execution.checker_runtime import CheckerRuntime

    # A rejected location can still have led to an independent inventory of the right table.
    table_reads: dict[str, ClauseProof | None] = {}
    records = check_review(review, target=target, program=program, reader=reader, unavailable=unavailable, send_delta=True, criteria=criteria, table_reads=table_reads)
    for item in records:
        if item["decision"] not in {"confirmed", "rejected"} or item["program_status"] == "ERR":
            continue
        clause = item["clause_id"]
        finding = program[clause]
        plan = criteria[clause]
        if not finding.get("proof"):
            continue
        initial_rejection = item.get("rejection")
        if initial_rejection in {"inspection_timeout", "inspection_failed"}:
            continue
        extra: tuple[TableHeader | ImageReading, ...] = ()
        try:
            baseline = ClauseProof.model_validate(finding["proof"])
            kind = inspection_kind(plan, baseline, reader.inputs[target.file_version_id].filename)
            if not kind:
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError
            rule = next(r["rule_to_check"] for r in target.rules["rules"] if r["id"] == clause)
            if clause in table_reads:
                proof = table_reads[clause]
            elif kind == "table":
                proof = reader.inspect(target.file_version_id, plan, rule, baseline)
            else:
                from documents.model_calls import model_call_scope

                with (
                    runner.grant.access_scope(),
                    runner.grant.record_calls(),
                    model_call_scope(stage="review", target=target.file_version_id, clause=clause),
                    closing(CheckerRuntime(allow_model_tools=True, vision_wait=reader.vision_wait)) as runtime,
                    bind_runtime(runtime),
                    bind_clause_deadline(deadline - time.monotonic()),
                ):
                    proof = reader.inspect(target.file_version_id, plan, rule, baseline)
            if time.monotonic() >= deadline:
                raise TimeoutError
            if proof is None:
                continue
            extra = (*proof.table_headers, *proof.image_readings[len(baseline.image_readings) :])
            reason = proof.derive_reason()[:2000]
        except InterruptedSurvey as exc:
            failure = _inspection_failure(item, exc, deadline=deadline)
            item["interruption"] = failure["rejection"]
            extra = exc.readings
            reason = failure["reason"]
        except Exception as exc:
            item.update(_inspection_failure(item, exc, deadline=deadline))
        if extra:
            item.pop("rejection", None)
            item.pop("proposed_status", None)
            item.update(decision="corrected", survey=[r.model_dump(mode="json") for r in extra], reason=reason)
        if initial_rejection and item.get("rejection") != initial_rejection:
            item["proposal_rejection"] = initial_rejection
    return records


def _review_target(
    index: int,
    snapshot: ExecutionSnapshot,
    sources: Mapping[str, bytes],
    criteria: Mapping[str, BoundObligation],
    findings: Sequence[Mapping[str, Any]],
    *,
    runner_for: Callable[[str], Any],
    reader: OriginalReader,
    work: Path,
    unavailable: frozenset[str],
    review_seconds: int,
    started: Callable[[int], None],
) -> dict[str, Any]:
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
    # Live steps and gateway requests name the file they belong to.
    runner = runner_for(target.file_version_id)
    if hasattr(runner, "target_id") and not getattr(runner, "target_id", None):
        runner.target_id = target.file_version_id
    deadline = began + review_seconds
    feedback: str | None = None
    state: dict[str, Any] = {"state": "degraded", "reason": "deep_review_failed"}
    for attempt in range(REVIEW_ATTEMPTS):
        if time.monotonic() >= deadline:
            state = {"state": "degraded", "reason": "deep_timeout"}
            break
        stage = work / f"review-{index}-{attempt}"
        stage.mkdir(parents=True)
        prompt = stage_review(stage, snapshot, sources, target, program, unavailable, feedback, criteria=criteria)
        try:
            review = runner.run(stage, prompt, DeepReview, deadline)
            records = _inspect_originals(review, program, reader, target, criteria, unavailable, runner, deadline)
            state = {"state": "completed", "reviews": records}
            break
        except ValueError as exc:
            timed_out = time.monotonic() >= deadline
            state = {
                "state": "degraded",
                "reason": "deep_timeout" if timed_out else ("deep_review_failed" if isinstance(exc, ModelProtocolError) else "deep_review_invalid"),
                "detail": exc.detail if isinstance(exc, ModelProtocolError) else type(exc).__name__,
            }
            # Pi owns transport retries. Only a completed review can correct its output.
            if isinstance(exc, ModelProtocolError) and not isinstance(exc, InvalidModelArtifact):
                break
            feedback = str(exc)[:1500]
        except TimeoutError:
            state = {"state": "degraded", "reason": "deep_timeout"}
            break
        except Exception as exc:
            state = {"state": "degraded", "reason": "deep_review_failed", "detail": type(exc).__name__}
            break
    state["usage"] = {
        "seconds": round(time.monotonic() - began, 1),
        "input_tokens": runner.input_tokens,
        "output_tokens": runner.output_tokens,
        "usage_known": getattr(runner, "usage_known", True),
    }
    return state


# ----------------------------------------------------------------- host side


def _evidence_format(filename: str) -> str | None:
    kind = _suffix(filename)
    return kind if kind in {"xlsx", "xls", "xlsm", "pdf", "docx", "doc", "png", "jpg", "jpeg", "webp", "txt", "md"} else None


def _survey_interruption(item: Mapping[str, Any]) -> str | None:
    code = item.get("interruption")
    return code if item.get("decision") == "corrected" and "survey" in item and code in ("inspection_failed", "inspection_timeout") else None


def _host_record(raw: object, finding: Mapping[str, Any], target: FrozenTarget, reader: OriginalReader, unavailable: frozenset[str], plan: BoundObligation | None = None) -> dict[str, Any]:
    """Re-check the guest record and its proof against the frozen rules and inputs."""
    if not isinstance(raw, dict) or raw.get("program_status") != finding["status"] or not isinstance(raw.get("reason"), str) or not raw["reason"].strip():
        raise ValueError("record")
    decision = raw.get("decision")
    base = {"clause_id": raw["clause_id"], "program_status": finding["status"], "reason": raw["reason"][:2000]}
    if decision == "confirmed" and set(raw) == {"clause_id", "decision", "program_status", "reason"}:
        return {**base, "decision": "confirmed"}
    if "proposal_rejection" in raw and ("survey" in raw or raw.get("rejection") in ("inspection_failed", "inspection_timeout")):
        base["proposal_rejection"] = str(raw["proposal_rejection"])[:100]
    if decision == "rejected" and set(raw) == {*base, "decision", "proposed_status", "rejection"}:
        return {**base, "decision": "rejected", "proposed_status": raw["proposed_status"], "rejection": str(raw["rejection"])[:100]}
    if interruption := _survey_interruption(raw):
        base["interruption"] = interruption
    if decision == "corrected" and plan is not None and set(raw) == {*base, "decision", "survey"}:
        baseline = ClauseProof.model_validate(finding["proof"])
        readings = tuple(TableHeader.model_validate(entry) if "key" in entry else ImageReading.model_validate(entry) for entry in raw["survey"])
        rule = next(r["rule_to_check"] for r in target.rules["rules"] if r["id"] == base["clause_id"])
        proof = reader.inspect(target.file_version_id, plan, rule, baseline, readings)
        if proof is None:
            if "interruption" in base:
                base["rejection"] = base.pop("interruption")
                return {**base, "decision": "rejected", "proposed_status": None}
            raise ValueError("invalid_survey")
        return {**base, "decision": "corrected", "reason": proof.derive_reason()[:2000], "status": proof.status, "proof": proof.model_dump(mode="json")}
    if decision == "amended" and set(raw) == {"clause_id", "decision", "program_status", "reason", "base_receipt", "patches"}:
        proposal = ClauseReview(clause_id=base["clause_id"], reason=base["reason"], decision="amend_evidence", base_receipt=raw["base_receipt"], patches=raw["patches"])
    elif decision == "corrected" and set(raw) - {*base, "decision"} in ({"observations"}, {"discovery"}):
        proposal = ClauseReview.model_validate({key: value for key, value in raw.items() if key != "program_status"})
    else:
        raise ValueError("record")

    review = DeepReview(file_version_id=target.file_version_id, reviews=[proposal])
    (verified,) = check_review(review, target=target, program={proposal.clause_id: finding}, reader=reader, unavailable=unavailable, criteria={proposal.clause_id: plan} if plan else None)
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
    snapshot: ExecutionSnapshot, result: dict[str, Any], raw: object, reader: OriginalReader, *, criteria: Mapping[str, Mapping[str, BoundObligation]]
) -> tuple[dict[str, Any], dict[str, dict[str, str]], dict[tuple[str, str], dict[str, Any]]]:
    """Apply checked corrections to the validated program result.

    Returns the merged result, applicable deep states and per-clause review records.
    A target with no bound clauses and an available original has no result to review.
    A target whose review output is malformed keeps its program result and is
    reported as not deep-reviewed.
    """
    from audit.checker_core import validate_finding

    targets = {target.file_version_id: target for target in snapshot.targets}
    if not isinstance(raw, dict) or set(raw) != set(targets):
        raise ValueError("deep_output_invalid")
    originals = {item.file_version_id: item for item in snapshot.inputs}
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
            if state.get("detail") in _REVIEW_DETAILS:
                logger.warning("deep_review_degraded %s %s: %s", version, state["reason"], state["detail"])
            states[version] = {"state": "degraded", "reason": state["reason"]}
            findings.extend(program)
            continue
        try:
            if not isinstance(state, dict) or state.get("state") != "completed" or not isinstance(state.get("reviews"), list):
                raise ValueError("state")
            by_clause = {str(item["clause_id"]): item for item in program}
            interruptions = set()
            reviews = state["reviews"]
            if any(not isinstance(item, dict) for item in reviews) or sorted(item["clause_id"] for item in reviews) != sorted(by_clause):
                raise ValueError("clauses")
            for item in reviews:
                prior = by_clause[item["clause_id"]]
                finding = prior
                try:
                    record = _host_record(item, finding, target, reader, unavailable, criteria[version].get(item["clause_id"]))
                    review_baseline: ClauseProof | None = None
                    if record["decision"] == "corrected":
                        if _evidence_format(originals[version].filename) is None:
                            record = {key: record[key] for key in ("clause_id", "program_status", "reason")} | {
                                "decision": "rejected",
                                "proposed_status": record["status"],
                                "rejection": "evidence_format",
                            }
                        else:
                            review_baseline = ClauseProof.model_validate(finding["proof"]) if "observations" in item else None
                            if finding["status"] != "ERR":
                                record["program_reason"] = finding["suggestions"]
                            finding = {key: finding[key] for key in ("clause_id", "classification", "item", "priority")} | {"proof": record["proof"]}
                    elif record["decision"] == "amended":
                        finding = _amended_item(finding, record)
                    if record["decision"] in {"corrected", "amended"}:
                        finding = validate_finding(finding, target=target, originals=originals, text_reader=reader, clause_field_criteria=criteria[version], review_of=review_baseline)
                        if finding["status"] != record.get("status", record["program_status"]):
                            record = {k: record[k] for k in ("clause_id", "program_status", "reason")} | {"decision": "rejected", "proposed_status": record.get("status"), "rejection": "invalid_proof"}
                            finding = prior
                except _READ_FAILURES as exc:
                    record = _inspection_failure(item, exc)
                    finding = prior
                except (ValueError, KeyError, TypeError):
                    if item.get("decision") not in {"corrected", "amended"} or item.get("program_status") != prior["status"]:
                        raise
                    finding = prior
                    record = {
                        "clause_id": item["clause_id"],
                        "program_status": finding["status"],
                        "decision": "rejected",
                        "proposed_status": None,
                        "reason": "订正未通过核验",
                        "rejection": "invalid_proof",
                    }
                # Rejecting the returned evidence does not complete the rest of the survey.
                if record["decision"] == "rejected" and (interruption := _survey_interruption(item)) and record.get("rejection") != interruption:
                    record["interruption"] = interruption
                by_clause[record["clause_id"]] = finding
                interruptions.update({record.get("interruption"), record.get("rejection")} & {"inspection_failed", "inspection_timeout"})
                records[(version, record["clause_id"])] = {key: value for key, value in record.items() if key != "proof"}
            findings.extend(by_clause.values())
            states[version] = {"state": "degraded", "reason": "deep_timeout" if "inspection_timeout" in interruptions else "deep_review_failed"} if interruptions else {"state": "completed"}
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning("deep_review_invalid %s: %s", version, str(exc)[:200])
            for clause in [key for key in records if key[0] == version]:
                records.pop(clause)
            states[version] = {"state": "degraded", "reason": "deep_review_invalid"}
            findings.extend(program)
    return {**result, "findings": findings}, states, records
