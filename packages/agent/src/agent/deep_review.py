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
from pathlib import Path
from typing import Any, Literal

from audit.checker_core import ExecutionSnapshot, FrozenTarget, ProofChecker
from audit.contracts import proof_result_fields
from audit.models import ExcelCell, ExcelRange, Locator, PdfPage, public_locator
from audit.proofs import (
    BlockedGap,
    ClauseProof,
    InBoundsExpect,
    Met,
    NonEmptyExpect,
    PointOutcome,
    ReadScope,
    RuleGap,
    SupplyDefect,
    TargetDefect,
    Undetermined,
    Violated,
    bound_value,
    violates_bounds,
)
from audit.tools.compare import compact
from pydantic import BaseModel, ConfigDict, Field, ValidationError

logger = logging.getLogger(__name__)

Decision = Literal["confirmed", "corrected", "amend_evidence"]
# Why one target was not deep-reviewed; it keeps its program result.
DEGRADE_REASONS = frozenset({"deep_timeout", "deep_review_failed", "deep_review_invalid", "deep_input_missing"})
REVIEW_ATTEMPTS = 2
MAX_EVIDENCE = 12
CORRECTED_PREFIX = "深度复核订正"
# One vocabulary with the web app (apps/web/src/audit/status-labels.ts).
PROGRAM_STATUS_LABEL = {"PASS": "符合", "NG": "不符合", "UNABLE": "无法判断", "ERR": "技术错误", "NA": "不适用"}
_IMAGES = frozenset({"png", "jpg", "jpeg", "webp"})
_WORKBOOKS = frozenset({"xlsx", "xls", "xlsm"})
# The public locators the original reader can open here; a pdf_page region is not one.
_REVIEW_LOCATOR_KINDS = frozenset({"xlsx_cell", "xlsx_range", "pdf_page", "docx_paragraph", "docx_cell"})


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

    def __init__(self, snapshot: ExecutionSnapshot, sources: Mapping[str, bytes], directory: Path) -> None:
        self.snapshot = snapshot
        self.inputs = {item.file_version_id: item for item in snapshot.inputs}
        self.sources, self.directory = sources, directory
        self._parsed: dict[str, Any] = {}
        self._lock = threading.Lock()

    def _path(self, version: str) -> Path:
        item = self.inputs[version]
        path = self.directory / f"{len(self._parsed)}-{abs(hash(version))}.{_suffix(item.filename) or 'bin'}"
        path.write_bytes(self.sources[version])
        return path

    def _open(self, version: str) -> Any:
        if version not in self._parsed:
            kind = _suffix(self.inputs[version].filename)
            if kind in _WORKBOOKS:
                from documents.excel import load_excel_workbook

                self._parsed[version] = load_excel_workbook(str(self._path(version)))
            elif kind == "pdf":
                import fitz

                with fitz.open(stream=self.sources[version], filetype="pdf") as document:
                    self._parsed[version] = [page.get_text() for page in document]
            elif kind == "docx":
                import docx

                self._parsed[version] = docx.Document(str(self._path(version)))
            else:
                self._parsed[version] = None
        return self._parsed[version]

    def _cell(self, sheet: Any, ref: str) -> object:
        for merged in sheet.merged_cells.ranges:
            if ref in merged:
                return sheet.cell(merged.min_row, merged.min_col).value
        return sheet[ref].value

    def unique_operand_cell(self, version: str, area: Mapping[str, Any], cell: str, operand: str) -> bool:
        """Find an exact (not normalized or fuzzy) original value inside the already-bound source range."""
        from openpyxl.utils.cell import get_column_letter, range_boundaries

        x1, y1, x2, y2 = range_boundaries(f"{area['start']}:{area['end']}")
        if (x2 - x1 + 1) * (y2 - y1 + 1) > 4000:  # Same supported range as text_at.
            return False
        with self._lock:
            book = self._open(version)
            if not hasattr(book, "sheetnames") or area["sheet"] not in book.sheetnames:
                return False
            sheet = book[area["sheet"]]
            found = False
            for row in range(y1, y2 + 1):
                for col in range(x1, x2 + 1):
                    ref = f"{get_column_letter(col)}{row}"
                    value = self._cell(sheet, ref)
                    if value is not None and str(value) == operand:
                        if ref != cell:
                            return False
                        found = True
            return found

    def text_at(self, version: str, locator: Mapping[str, Any], *, verbatim: bool = False) -> str | None:
        """The original text at a locator, or None when it cannot be read there."""
        with self._lock:
            return self._text_at(version, locator, verbatim=verbatim)

    def _text_at(self, version: str, locator: Mapping[str, Any], *, verbatim: bool) -> str | None:
        def text(value):
            return ("" if value is None else str(value)) if verbatim else _normalize(value)

        kind = _suffix(self.inputs[version].filename)
        opened = self._open(version)
        if locator["kind"] in {"xlsx_cell", "xlsx_range"}:
            if kind not in _WORKBOOKS or locator["sheet"] not in opened.sheetnames:
                return None
            sheet = opened[locator["sheet"]]
            from openpyxl.utils import get_column_letter
            from openpyxl.utils.cell import coordinate_to_tuple, range_boundaries

            max_row, max_col = max(1, sheet.max_row or 1), max(1, sheet.max_column or 1)
            if locator["kind"] == "xlsx_cell":
                row, col = coordinate_to_tuple(locator["cell"])
                if row > max_row + 1 or col > max_col + 1:
                    return None
                return text(self._cell(sheet, locator["cell"]))
            low_col, low_row, high_col, high_row = range_boundaries(f"{locator['start']}:{locator['end']}")
            if high_row > max_row + 1 or high_col > max_col + 1 or (high_col - low_col + 1) * (high_row - low_row + 1) > 4000:
                return None
            return ("\0" if verbatim else "").join(text(self._cell(sheet, f"{get_column_letter(col)}{row}")) for row in range(low_row, high_row + 1) for col in range(low_col, high_col + 1))
        if locator["kind"] == "pdf_page":
            if kind != "pdf" or not 1 <= locator["page"] <= len(opened):
                return None
            return text(opened[locator["page"] - 1])
        if locator["kind"] == "docx_paragraph":
            if kind != "docx" or not 1 <= locator["paragraph"] <= len(opened.paragraphs):
                return None
            return text(opened.paragraphs[locator["paragraph"] - 1].text)
        if locator["kind"] == "docx_cell":
            if kind != "docx" or not 1 <= locator["table"] <= len(opened.tables):
                return None
            table = opened.tables[locator["table"] - 1]
            if not 1 <= locator["row"] <= len(table.rows) or not 1 <= locator["column"] <= len(table.columns):
                return None
            return text(table.cell(locator["row"] - 1, locator["column"] - 1).text)
        return None


def _typed_locator(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in _REVIEW_LOCATOR_KINDS or "region" in raw:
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


def _patched_proof(raw_proof: Mapping[str, Any], patches: Sequence[Mapping[str, Any]]) -> tuple[ClauseProof, list[dict[str, Any]]]:
    proof_data = ClauseProof.model_validate(raw_proof).model_dump(mode="json")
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
    # A question beside an NG verdict is the SQE's check, never answered into the verdict (answers recompute UNABLE
    # clauses only): it leaves nothing pending that a checked correction would bypass.
    if finding.get("clarifications") or finding.get("status") != "NG" and any(finding.get(key) for key in ("fact_questions", "fact_evaluation")):
        return "unresolved_obligations"
    return None


def _check_proof_sources(proof: ClauseProof, reader: OriginalReader, allowed_versions: frozenset[str]) -> str | None:
    cited = proof.cited_sources()
    if not cited:
        return "evidence_missing"
    if len(cited) > MAX_EVIDENCE:
        return "too_many_sources"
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
        try:
            original = reader.text_at(version, locator, verbatim=True)
        except Exception:
            return "original_unreadable"
        if original is None:
            return "locator_not_in_original"
        if locator["kind"] == "pdf_page" and not _normalize(original):
            return "scanned_page"
        if source not in blank_sources and not source.excerpt.strip() and locator["kind"] != "xlsx_range":
            return "evidence_missing"
    return None


def _field_matches_excerpt(field: str, excerpt: str) -> bool:
    key = compact(field)
    haystack = compact(excerpt)
    if not key or not haystack:
        return False
    if key in haystack:
        return True
    return len(key) >= 2 and any(key[idx : idx + 2] in haystack for idx in range(len(key) - 1))


def _refutes_program_target_defect(finding: Mapping[str, Any], candidate: ClauseProof, target_version: str) -> bool:
    if finding.get("status") != "NG" or candidate.status != "PASS" or (raw_proof := finding.get("proof")) is None:
        return True
    try:
        program_proof = ClauseProof.model_validate(raw_proof)
    except ValidationError:
        return False
    target_defects = [point for point in program_proof.proof_points() if isinstance(point, TargetDefect)]
    if not target_defects:
        return True
    defect = target_defects[0]
    expect = defect.expect
    witnesses = [witness for outcome in candidate.outcomes if isinstance(outcome, Met) for witness in outcome.witnesses if witness.file_version_id == target_version]
    if not witnesses:
        return False
    from openpyxl.utils.cell import coordinate_to_tuple, range_boundaries

    for witness in witnesses:
        candidates = [witness.excerpt.strip()]
        for line in witness.excerpt.splitlines():
            if (split := re.search(r"[:：]", line)) is not None:
                candidates.append(line[split.end() :].strip())
        if isinstance(expect, InBoundsExpect):
            satisfies = any(
                (amount := bound_value(val, expect.unit)) is not None and not violates_bounds(amount, expect.lower, expect.upper, expect.lower_inclusive, expect.upper_inclusive)
                for val in candidates
                if val
            )
        else:
            satisfies = any(not expect.is_violated_by(val) for val in candidates if val)
        if not satisfies:
            continue
        if not isinstance(expect, NonEmptyExpect):
            return True
        if isinstance(defect.source.locator, ExcelCell) and isinstance(witness.locator, (ExcelCell, ExcelRange)) and witness.locator.sheet == defect.source.locator.sheet:
            d_row, d_col = coordinate_to_tuple(defect.source.locator.cell)
            if isinstance(witness.locator, ExcelCell):
                w_row, w_col = coordinate_to_tuple(witness.locator.cell)
                w_c1, w_r1, w_c2, w_r2 = w_col, w_row, w_col, w_row
            else:
                w_c1, w_r1, w_c2, w_r2 = range_boundaries(f"{witness.locator.start}:{witness.locator.end}")
            if w_c1 <= d_col <= w_c2 or w_r1 <= d_row <= w_r2 or _field_matches_excerpt(defect.field, witness.excerpt):
                return True
        elif _field_matches_excerpt(defect.field, witness.excerpt):
            return True
    return False


class _ReviewTextReader:
    def __init__(self, reader: OriginalReader) -> None:
        self._reader = reader

    def locator_exists(self, version: str, locator: Locator) -> bool:
        if version not in self._reader.inputs:
            return False
        if _suffix(self._reader.inputs[version].filename) in _IMAGES:
            return isinstance(locator, PdfPage) and locator.page == 1 and locator.region is None
        return self._reader.text_at(version, locator.model_dump(mode="json"), verbatim=True) is not None

    def __call__(self, version: str, locator: Locator) -> str | None:
        return self._reader.text_at(version, locator.model_dump(mode="json"), verbatim=True)


def check_review(
    review: DeepReview,
    *,
    target: FrozenTarget,
    program: Mapping[str, Mapping[str, Any]],
    reader: OriginalReader,
    unavailable: frozenset[str],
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
    text_reader = _ReviewTextReader(reader)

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
                    patched, _ = _patched_proof(finding["proof"], patch_dicts)
                    if source_error := _check_proof_sources(patched, reader, allowed_versions):
                        raise ValueError(source_error)
                    checked = ProofChecker.verify_clause_proof(
                        patched, target_version=target.file_version_id, allowed_versions=allowed_versions, rule_text=rules_by_id.get(clause, ""), text_reader=text_reader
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
            problem = _check_proof_sources(proof, reader, allowed_versions)
            if problem is None:
                checked = ProofChecker.verify_clause_proof(
                    proof, target_version=target.file_version_id, allowed_versions=allowed_versions, rule_text=rules_by_id.get(clause, ""), text_reader=text_reader
                )
                if checked.ok and checked.proof is not None:
                    if not _refutes_program_target_defect(finding, checked.proof, target.file_version_id):
                        problem = "target_defect_unanswered"
                    else:
                        records.append({**record, "decision": "corrected", "status": checked.proof.status, "proof": checked.proof.model_dump(mode="json")})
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
            state = {"state": "completed", "reviews": check_review(review, target=target, program=program, reader=reader, unavailable=unavailable)}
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


def _host_record(raw: object, finding: Mapping[str, Any], target: FrozenTarget, snapshot: ExecutionSnapshot, known: set[str], snapshot_digest: str) -> dict[str, Any]:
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
        if raw["base_receipt"] != _receipt(finding, snapshot_digest) or not isinstance(raw["patches"], list):
            raise ValueError("stale_baseline")
        edits = [PointEdit.model_validate(patch) for patch in raw["patches"]]
        if any(citation.file_version_id not in known for _, _, citation in _source_edits(finding, edits, snapshot)):
            raise ValueError("file_not_in_round")
        patch_dicts = [edit.model_dump(exclude_none=True) for edit in edits]
        if finding.get("proof") is None:
            raise ValueError("record")
        patched, _ = _patched_proof(finding["proof"], patch_dicts)
        sources = patched.cited_sources()
        if not 1 <= len(sources) <= MAX_EVIDENCE or any(_typed_locator(source.locator.model_dump(mode="json")) is None for source in sources):
            raise ValueError("record")
        rule_text = next((str(rule.get("rule_to_check") or "") for rule in target.rules.get("rules", ()) if isinstance(rule, Mapping) and str(rule.get("id")) == raw["clause_id"]), "")
        checked = ProofChecker.verify_clause_proof(patched, target_version=target.file_version_id, allowed_versions=known, rule_text=rule_text)
        if not checked.ok or checked.proof is None or checked.proof.status != finding["status"]:
            raise ValueError("record")
        digests = {item.file_version_id: item.sha256 for item in snapshot.inputs}
        if any(source.source_sha256 is not None and source.source_sha256 != digests[source.file_version_id] for source in sources):
            raise ValueError("record")
        return {**base, "decision": "amended", "base_receipt": raw["base_receipt"], "patches": patch_dicts}
    if decision != "corrected" or set(raw) != {"clause_id", "decision", "program_status", "reason", "status", "proof"}:
        raise ValueError("record")
    if _protected_reason(finding) or raw["status"] not in {"PASS", "NG", "NA", "UNABLE"} or raw["status"] == finding["status"]:
        raise ValueError("record")
    try:
        proof = ClauseProof.model_validate(raw["proof"])
    except ValidationError as exc:
        raise ValueError("record") from exc
    sources = proof.cited_sources()
    if not 1 <= len(sources) <= MAX_EVIDENCE or any(_typed_locator(source.locator.model_dump(mode="json")) is None for source in sources):
        raise ValueError("record")
    rule_text = next((str(rule.get("rule_to_check") or "") for rule in target.rules.get("rules", ()) if isinstance(rule, Mapping) and str(rule.get("id")) == raw["clause_id"]), "")
    checked = ProofChecker.verify_clause_proof(proof, target_version=target.file_version_id, allowed_versions=known, rule_text=rule_text)
    if not checked.ok or checked.proof is None or checked.proof.status != raw["status"]:
        raise ValueError("record")
    digests = {item.file_version_id: item.sha256 for item in snapshot.inputs}
    if any(source.source_sha256 is not None and source.source_sha256 != digests[source.file_version_id] for source in sources):
        raise ValueError("record")
    return {**base, "decision": "corrected", "status": checked.proof.status, "proof": checked.proof.model_dump(mode="json")}


def _amended_item(finding: Mapping[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    """Apply only checked excerpt edits. Preserve source order (operand roles), other points,
    verdict, scope and obligations. The public receipt retains each original source."""
    patched, history = _patched_proof(finding["proof"], record["patches"])
    record["patches"] = history
    evidence = finding["evidence"]
    return {
        **finding,
        "proof": patched.model_dump(mode="json"),
        "evidence": {**evidence, "sources": [source.model_dump(mode="json") for source in patched.cited_sources()]},
    }


def _corrected_item(finding: Mapping[str, Any], record: Mapping[str, Any], filename: str) -> dict[str, Any] | None:
    """The merged result item: the reviewer's verdict with its checked evidence, the program's verdict kept in the text."""
    fmt = _evidence_format(filename)
    if fmt is None:
        return None
    proof = ClauseProof.model_validate(record["proof"])
    # The program's verdict in the site's own words; a technical failure carries no business text worth showing.
    status = str(record["program_status"])
    program = "" if status == "ERR" else str(finding.get("suggestions") or "").strip()
    text = f"{CORRECTED_PREFIX}（程序原结论 {PROGRAM_STATUS_LABEL.get(status, status)}{'：' + program[:300] if program else ''}）：{record['reason']}"
    fields = proof_result_fields(proof, source_format=fmt)
    fields["suggestions"] = text
    versions = {str(finding["file_version_id"]), *(source.file_version_id for source in proof.cited_sources())}
    for point in proof.proof_points():
        if isinstance(point, SupplyDefect):
            versions.update(point.checked_versions)
    return {
        "clause_id": finding["clause_id"],
        "classification": finding.get("classification") or "",
        "item": finding.get("item") or "",
        "priority": finding.get("priority") or "",
        **fields,
        "checks_performed": 1,
        "clarifications": finding.get("clarifications") or [],
        "evidence_file_version_ids": sorted(versions),
    }


def merge_reviews(snapshot: ExecutionSnapshot, result: dict[str, Any], raw: object) -> tuple[dict[str, Any], dict[str, dict[str, str]], dict[tuple[str, str], dict[str, Any]]]:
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
    known = {item.file_version_id for item in snapshot.inputs}
    snapshot_digest = snapshot.input_digest
    filenames = {item.file_version_id: item.filename for item in snapshot.inputs}
    unavailable = set(result.get("unavailable_sources", ()))
    known -= unavailable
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
            checked = [_host_record(item, by_clause.get(str(item.get("clause_id")) if isinstance(item, dict) else "") or {}, target, snapshot, known, snapshot_digest) for item in state["reviews"]]
            if sorted(item["clause_id"] for item in checked) != sorted(by_clause):
                raise ValueError("clauses")
            merged = []
            for record in checked:
                finding = by_clause[record["clause_id"]]
                corrected = _corrected_item(finding, record, filenames[version]) if record["decision"] == "corrected" else None
                if record["decision"] == "corrected" and corrected is None:
                    record = {key: record[key] for key in ("clause_id", "program_status", "reason")} | {"decision": "rejected", "proposed_status": record["status"], "rejection": "evidence_format"}
                if record["decision"] == "amended":
                    corrected = _amended_item(finding, record)
                merged.append(corrected or finding)
                records[(version, record["clause_id"])] = {key: value for key, value in record.items() if key != "proof"}
            findings.extend(validate_results(merged, target=target, inputs=snapshot.inputs)["findings"])
            states[version] = {"state": "completed"}
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning("deep_review_invalid %s: %s", version, str(exc)[:200])
            for clause in [key for key in records if key[0] == version]:
                records.pop(clause)
            states[version] = {"state": "degraded", "reason": "deep_review_invalid"}
            findings.extend(program)
    return {**result, "findings": findings}, states, records
