"""Suite-level coverage and immutable execution contracts, without Python MRO routing."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cache, lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from openpyxl.utils.cell import coordinate_to_tuple
from pydantic import ValidationError

from audit.contracts import AuditResultItem, EvidenceSource, GroupContextInput, proof_result_fields, reviewed_finding_reason
from audit.models import Artifact, ExcelCell, ExcelRange, ExcelSheet, FileSpan, Locator, PdfBlock, PdfCell, PdfPage, WordCell, WordParagraph, public_locator
from audit.proofs import (
    AllOf,
    AnyOf,
    BlockedGap,
    BooleanFactEvaluation,
    BoundObligation,
    BoundReport,
    BoundsCriterion,
    ClauseCriteria,
    ClauseProof,
    ConditionalCriterion,
    ConflictDefect,
    EqualsExpect,
    FutureDatesExpect,
    InBoundsExpect,
    InSetExpect,
    Met,
    NonEmptyExpect,
    NotApplicable,
    PointOutcome,
    ReadScope,
    RelationCheckpoint,
    RelationCriterion,
    RuleGap,
    ScopeDefect,
    SupplyDefect,
    TargetCheckpoint,
    TargetDefect,
    Undetermined,
    UnreadGap,
    ValueComparison,
    Violated,
    outcome_sources,
)
from audit.tools.compare import FieldLabel, compact, inline_field_value
from audit.tools.unread_regions import aggregate_unread_gaps, independent_gap_ids, locator_covers, source_covers

_DIGEST = re.compile(r"^[a-f0-9]{64}$")
_ENTRYPOINT = re.compile(r"^[a-zA-Z_]\w*:[a-zA-Z_]\w*$")

# The non-secret identity of the models an operation froze. Only an enterprise's own model names its Deep effort.
OPTIONAL_MODEL_IDENTITY_KEYS = frozenset({"coding_effort"})
MODEL_IDENTITY_KEYS = frozenset({"source", "provider", "model", "vision_model", "coding_model", "revision", "deployment"}) | OPTIONAL_MODEL_IDENTITY_KEYS


def _json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def _digest(value: Any) -> str:
    return hashlib.sha256(_json(value)).hexdigest()


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


def rule_digest(rules: Mapping[str, Any], appendix: Sequence[Mapping[str, Any]] = ()) -> str:
    """IDs alone are insufficient: rule text and confirmed appendices are authority."""
    return _digest({"rules": _thaw(rules), "appendix": _thaw(tuple(appendix))})


def runtime_revision(policy_revision: str, library_revision: str) -> str:
    """One shared identity for runtime policy, deployment and installed library."""
    if not policy_revision or not library_revision:
        raise ValueError("runtime_identity_required")
    return "checker-core-v1:" + _digest({"policy_revision": policy_revision, "library_revision": library_revision})


def checker_digest(files: Mapping[str, bytes]) -> str:
    hasher = hashlib.sha256()
    for name in sorted(files):
        hasher.update(name.encode())
        hasher.update(b"\0")
        hasher.update(files[name])
        hasher.update(b"\0")
    return hasher.hexdigest()


@dataclass(frozen=True)
class RuleBinding:
    suite_key: str
    checker_digest: str
    entrypoints: Mapping[str, str]
    validated_rule_digest: str | None = None

    def __post_init__(self) -> None:
        if not self.suite_key or not _DIGEST.fullmatch(self.checker_digest):
            raise ValueError("invalid_rule_binding")
        if self.validated_rule_digest is not None and not _DIGEST.fullmatch(self.validated_rule_digest):
            raise ValueError("invalid_validated_rule_digest")
        if any(not clause or not _ENTRYPOINT.fullmatch(entrypoint) for clause, entrypoint in self.entrypoints.items()):
            raise ValueError("invalid_rule_entrypoint")
        object.__setattr__(self, "entrypoints", MappingProxyType(dict(self.entrypoints)))

    def to_dict(self) -> dict:
        return {"suite_key": self.suite_key, "checker_digest": self.checker_digest, "entrypoints": dict(self.entrypoints), "validated_rule_digest": self.validated_rule_digest}


@dataclass(frozen=True)
class ValidationRecord:
    suite_digest: str
    rule_digest: str
    checker_digest: str
    related_suite_digests: Mapping[str, str]
    library_revision: str

    def __post_init__(self) -> None:
        if not self.library_revision or any(not _DIGEST.fullmatch(value) for value in (self.suite_digest, self.rule_digest, self.checker_digest, *self.related_suite_digests.values())):
            raise ValueError("invalid_validation_identity")
        object.__setattr__(self, "related_suite_digests", MappingProxyType(dict(self.related_suite_digests)))

    def status(self, *, suite_digest: str, rule_digest: str, checker_digest: str, related_suite_digests: Mapping[str, str], library_revision: str) -> dict:
        # Compare the direct dependency's content, never its validation status.
        valid = (self.suite_digest, self.rule_digest, self.checker_digest, dict(self.related_suite_digests)) == (suite_digest, rule_digest, checker_digest, dict(related_suite_digests))
        return {"state": "verified" if valid else "stale", "samples_not_rerun": self.library_revision != library_revision}


@dataclass(frozen=True)
class FrozenInput:
    file_version_id: str
    sha256: str
    role: Literal["target", "reference"]
    filename: str
    document_type: str | None = None
    file_id: str = ""
    customer: str | None = None
    model: str | None = None
    part: str | None = None
    project_id: str = "default"
    rule_revision_id: str = ""
    rules: Mapping[str, Any] | None = None
    appendix: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self) -> None:
        if not self.file_version_id or not _DIGEST.fullmatch(self.sha256) or self.role not in {"target", "reference"} or not self.filename:
            raise ValueError("invalid_frozen_input")
        if bool(self.rule_revision_id) != (self.rules is not None) or (self.appendix and self.rules is None):
            raise ValueError("incomplete_frozen_source_rule")
        object.__setattr__(self, "rules", _freeze(self.rules))
        object.__setattr__(self, "appendix", _freeze(self.appendix))

    def to_dict(self) -> dict:
        return {
            "file_version_id": self.file_version_id,
            "sha256": self.sha256,
            "role": self.role,
            "filename": self.filename,
            "document_type": self.document_type,
            "file_id": self.file_id,
            "customer": self.customer,
            "model": self.model,
            "part": self.part,
            "project_id": self.project_id,
            "rule_revision_id": self.rule_revision_id,
            "rules": _thaw(self.rules),
            "appendix": _thaw(self.appendix),
        }


@dataclass(frozen=True)
class FrozenTarget:
    file_version_id: str
    suite_revision_id: str
    suite_key: str
    suite_digest: str
    rules: Mapping[str, Any]
    binding: RuleBinding
    appendix: tuple[Mapping[str, Any], ...] = ()
    verification: Literal["verified", "unverified"] = "unverified"
    related_suite_digests: Mapping[str, str] = field(default_factory=dict)
    samples_not_rerun: bool = False

    def __post_init__(self) -> None:
        if not self.file_version_id or not self.suite_revision_id or not _DIGEST.fullmatch(self.suite_digest) or self.binding.suite_key != self.suite_key:
            raise ValueError("invalid_frozen_target")
        if self.verification not in {"verified", "unverified"}:
            raise ValueError("invalid_verification_state")
        ids = clause_ids(self.rules)
        if not set(self.binding.entrypoints) <= set(ids):
            raise ValueError("binding_unknown_clause")
        if self.verification == "verified" and self.binding.validated_rule_digest != rule_digest(self.rules, self.appendix):
            raise ValueError("binding_rule_digest_mismatch")
        object.__setattr__(self, "rules", _freeze(self.rules))
        object.__setattr__(self, "appendix", _freeze(self.appendix))
        object.__setattr__(self, "related_suite_digests", MappingProxyType(dict(self.related_suite_digests)))

    def to_dict(self) -> dict:
        return {
            "file_version_id": self.file_version_id,
            "suite_revision_id": self.suite_revision_id,
            "suite_key": self.suite_key,
            "suite_digest": self.suite_digest,
            "rules": _thaw(self.rules),
            "appendix": _thaw(self.appendix),
            "binding": self.binding.to_dict(),
            "verification": self.verification,
            "related_suite_digests": dict(self.related_suite_digests),
            "samples_not_rerun": self.samples_not_rerun,
        }


@dataclass(frozen=True)
class ExecutionSnapshot:
    tenant_id: str
    initiating_user_id: str
    inputs: tuple[FrozenInput, ...]
    targets: tuple[FrozenTarget, ...]
    runtime_revision: str
    library_revision: str
    model_identity: Mapping[str, str]
    round_id: str = ""
    schema_version: Literal["1"] = "1"

    def __post_init__(self) -> None:
        if not self.tenant_id or not self.initiating_user_id or not self.runtime_revision or not self.library_revision:
            raise ValueError("incomplete_execution_identity")
        # Identity is an allowlist, never a copy of Settings or provider config.
        if not set(self.model_identity) <= MODEL_IDENTITY_KEYS or any(not isinstance(value, str) for value in self.model_identity.values()):
            raise ValueError("invalid_model_identity")
        inputs, targets = tuple(self.inputs), tuple(self.targets)
        by_id = {item.file_version_id: item for item in inputs}
        if len(by_id) != len(inputs) or len({target.file_version_id for target in targets}) != len(targets):
            raise ValueError("duplicate_snapshot_file")
        if not targets or {target.file_version_id for target in targets} != {item.file_version_id for item in inputs if item.role == "target"}:
            raise ValueError("snapshot_target_mismatch")
        object.__setattr__(self, "inputs", inputs)
        object.__setattr__(self, "targets", targets)
        object.__setattr__(self, "model_identity", MappingProxyType(dict(self.model_identity)))

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "tenant_id": self.tenant_id,
            "initiating_user_id": self.initiating_user_id,
            "round_id": self.round_id,
            "inputs": [item.to_dict() for item in self.inputs],
            "targets": [target.to_dict() for target in self.targets],
            "runtime_revision": self.runtime_revision,
            "library_revision": self.library_revision,
            "model_identity": dict(self.model_identity),
        }

    @property
    def input_digest(self) -> str:
        return _digest(self.to_dict())

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ExecutionSnapshot:
        data = dict(raw)
        data["inputs"] = tuple(FrozenInput(**row) for row in data["inputs"])
        data["targets"] = tuple(FrozenTarget(**{**row, "binding": RuleBinding(**row["binding"])}) for row in data["targets"])
        return cls(**data)

    def validate_sources(self, sources: Mapping[str, bytes], *, unavailable: frozenset[str] = frozenset()) -> None:
        # Availability belongs to this execution attempt, never to the frozen
        # source identity. Only an explicit, disjoint disposition can omit bytes.
        if set(sources) & unavailable or set(sources) | unavailable != {item.file_version_id for item in self.inputs}:
            raise ValueError("snapshot_sources_mismatch")
        for item in self.inputs:
            if item.file_version_id in unavailable:
                continue
            if hashlib.sha256(sources[item.file_version_id]).hexdigest() != item.sha256:
                raise ValueError("snapshot_source_digest_mismatch")


def clause_ids(rules: Mapping[str, Any]) -> tuple[str, ...]:
    rows = rules.get("rules")
    if not isinstance(rows, (list, tuple)):
        raise ValueError("invalid_rule_items")
    ids = tuple(row.get("id") if isinstance(row, Mapping) else None for row in rows)
    if any(not isinstance(clause, str) or not clause.strip() for clause in ids) or len(set(ids)) != len(ids):
        raise ValueError("invalid_clause_ids")
    return ids  # type: ignore[return-value]


SEVERITIES = ("A", "B", "C")
# A reason must state the actual consequence, not a stance.
_EMPTY_REASONS = {"按经验", "经验判断", "综合判断", "综合考虑", "酌情", "视情况"}


def _graded(checked: dict, rule: Mapping[str, Any]) -> dict:
    """Final level = the rule default, or a checker override with a factual reason.

    Only an NG has a level. The level never changes the verdict.
    """
    default = rule.get("severity") if rule.get("severity") in SEVERITIES else None
    assigned, reason = checked.pop("severity", None), (checked.pop("severity_reason", None) or "").strip()
    checked.update(severity=None, severity_override=None)
    if checked["status"] != "NG":
        return checked
    if assigned and assigned != default:
        if len(reason) < 4 or reason.strip("。.，, ") in _EMPTY_REASONS:
            return {**checked, "status": "ERR", "suggestions": "级别覆盖缺少可核实的理由，未取得业务结论。"}
        checked["severity_override"] = {"default": default, "level": assigned, "reason": reason}
    checked["severity"] = assigned or default
    return checked


def freeze_published_finding(finding: dict, *, references: Sequence[str], frozen_rules: Mapping[str, tuple[str, Mapping[str, str]]], deep: bool = False) -> dict:
    """Verify product-shaped points using the same rules as the executor, against persisted round inputs."""
    raw = finding.get("locator")
    locator = dict(raw) if isinstance(raw, dict) else {}
    raw_semantic = locator.get("semantic")
    semantic = dict(raw_semantic) if isinstance(raw_semantic, dict) else {}
    target = locator.get("file_version_id")
    clause = locator.get("rule_item_id")
    frozen = frozen_rules.get(target) if isinstance(target, str) else None
    declared = frozen is not None and isinstance(clause, str) and clause in frozen[1]
    same_rule = declared and frozen is not None and semantic.get("clause_id") == clause and semantic.get("rule_version_id") == frozen[0] and not semantic.get("binding")
    rule_text = frozen[1][str(clause)] if declared and frozen is not None else ""

    if same_rule and semantic.get("diagnostic_schema_version") == "2" and "clause_proof" in semantic:
        observed_v2: dict[tuple[str, str, Locator, str], tuple[EvidenceSource, dict]] = {}
        raw_sources = semantic.get("sources")
        if isinstance(raw_sources, list):
            for source in raw_sources:
                if isinstance(source, dict) and source.get("file_version_id") in references:
                    try:
                        anchor = EvidenceSource.model_validate({key: source[key] for key in EvidenceSource.model_fields if key in source})
                        observed_v2[(*anchor.location_key, anchor.excerpt)] = (anchor, source)
                    except ValidationError:
                        continue
        checked_proof: ClauseProof | None = None
        cited: list[dict] = []
        try:
            candidate = ClauseProof.model_validate(semantic["clause_proof"])
            result = ProofChecker.check_evidence(
                candidate,
                target_version=target if isinstance(target, str) else "",
                allowed_versions=set(references),
                rule_text=rule_text,
            )
            if result.proof is not None and result.proof.status == finding.get("status"):
                for anchor in result.proof.cited_sources():
                    match = observed_v2.get((*anchor.location_key, anchor.excerpt))
                    if match is None or match[0].source_sha256 not in (None, anchor.source_sha256):
                        break
                    cited.append(match[1])
                else:
                    checked_proof = result.proof
        except ValidationError:
            checked_proof = None
        if checked_proof is not None:
            if not deep:
                semantic.pop("deep_review", None)
            for key_name in ("supply", "supply_needs", "field_findings", "diagnostic_points", "diagnostic_complete", "fact_questions", "fact_evaluation"):
                semantic.pop(key_name, None)
            projection = proof_result_fields(checked_proof, source_format=Path(str(locator.get("filename") or "")).suffix.lower().lstrip("."))
            for key_name in ("checks_performed", "assertions_performed", "scope", "empty_scope_basis"):
                if projection[key_name] is None:
                    semantic.pop(key_name, None)
                else:
                    semantic[key_name] = projection[key_name]
            semantic.update(
                rule_version_id=frozen[0] if declared and frozen is not None else "",
                clause_id=clause if isinstance(clause, str) else "",
                rule_text=rule_text,
                sources=cited,
                diagnostic_schema_version="2",
                clause_proof=checked_proof.model_dump(mode="json"),
                proof_points=[point.model_dump(mode="json") for point in checked_proof.proof_points()],
            )
            reason = reviewed_finding_reason(projection["suggestions"], checked_proof.status, semantic.get("deep_review"))
            return {**finding, "suggestions": reason, "locator": {**locator, "semantic": semantic}}

    # Historical v1 findings are already stored. Only new audit executions enter here.
    failed_semantic = {
        "rule_version_id": frozen[0] if declared and frozen is not None else "",
        "clause_id": clause if isinstance(clause, str) else "",
        "rule_text": rule_text,
        "diagnostic_schema_version": "2",
        "verification_scope": "checker_execution",
        "evidence_incomplete": True,
        "sources": [],
    }
    if isinstance(semantic.get("binding"), str):
        failed_semantic["binding"] = semantic["binding"]
    return {
        **finding,
        "status": "ERR",
        "suggestions": finding.get("suggestions") if finding.get("status") == "ERR" else "检查程序产出的证明未通过宿主核验。",
        "locator": {**locator, "semantic": failed_semantic},
    }


@dataclass(frozen=True)
class ProofCheckResult:
    ok: bool
    errors: tuple[str, ...]
    proof: ClauseProof | None = None


_OVERSIZED_RANGE_SENTINEL = "\x1f"
_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})


def _compact_preserving_digit_spaces(text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        start, end = match.start(), match.end()
        left_digit = start > 0 and text[start - 1].isascii() and text[start - 1].isdigit()
        right_digit = end < len(text) and ((text[end].isascii() and text[end].isdigit()) or (text[end] == "." and end + 1 < len(text) and text[end + 1].isascii() and text[end + 1].isdigit()))
        return " " if left_digit and right_digit else ""

    return re.sub(r"\s+", _replace, text)


def _contains_excerpt(excerpt: str, original: str) -> bool:
    if original in ("\0", _OVERSIZED_RANGE_SENTINEL) or "\0" in excerpt:
        return False
    parts = excerpt.split()
    if not parts:
        return True
    compact_original = _compact_preserving_digit_spaces(original)
    body = r"[\s\0]*".join(re.escape(part) for part in parts)
    prefix = r"(?<![0-9.+−-])" if parts[0][0].isascii() and parts[0][0].isdigit() else ""
    suffix = r"(?!\.?[0-9])" if parts[-1][-1].isascii() and parts[-1][-1].isdigit() else ""
    return re.search(prefix + body + suffix, compact_original) is not None


class _ProofTextReader:
    """Bounded reader verifying both structural excerpts and visual/structural coordinate existence."""

    def __init__(self, paths: Mapping[str, Path], group: GroupContextInput | None, *, cache_originals: bool = False) -> None:
        self._paths = paths
        self._group = group

        from documents.original import Original

        @lru_cache(maxsize=None if cache_originals else 1)
        def original(version: str) -> Original:
            return Original(version, paths[version])

        @cache
        def structure(version: str) -> dict[str, Any] | None:
            path = paths.get(version)
            if path is not None and path.suffix.lower() not in _IMAGE_SUFFIXES:
                try:
                    return original(version).snapshot
                except Exception:
                    return None
            return None

        self.original = original
        self._structure = structure

    @staticmethod
    def _coord(address: str) -> tuple[int, int]:
        from documents.table.address import col_number

        letters = "".join(ch for ch in address if ch.isalpha())
        digits = address[len(letters) :]
        return int(digits), col_number(letters)

    def _read_pdf_page(self, version: str, locator: PdfPage, *, read_text: bool) -> str | None:
        """Return None for an invalid citation; an existence check never extracts text."""
        import fitz

        path = self._paths.get(version)
        if path is None or path.suffix.lower() != ".pdf":
            return None
        try:
            text = None
            if read_text:
                text = self.original(version).printed_page(locator.page)
                if text is None:
                    return None
                bounds = text.rect
            else:
                with fitz.open(path) as document:
                    if document.needs_pass or locator.page > document.page_count:
                        return None
                    if locator.region is None:
                        return ""
                    page = document[locator.page - 1]
                    bounds = page.rect * page.derotation_matrix
            clip = None
            if locator.region is not None:
                rect = fitz.Rect(*(edge if coord is None else coord for coord, edge in zip(locator.region, bounds, strict=True)))
                # Producers can round a page edge to the nearest whole PDF point.
                if not (bounds + (-0.5, -0.5, 0.5, 0.5)).contains(rect):
                    return None
                clip = bounds & rect
                if clip.is_empty:
                    return None
            return text.text(clip).rstrip("\n") if text is not None else ""
        except (OSError, fitz.FileDataError):
            return None

    def excel_error(self, version: str, locator: Locator) -> str | None:
        from audit.evidence import resolve

        original = self._structure(version)
        return resolve(original, locator).excel_error if original is not None and isinstance(locator, ExcelCell) else None

    def text_window(self, version: str, area: ExcelRange, *, written_only: bool = False) -> bool:
        from audit.evidence import inspect_text_window

        original = self._structure(version)
        return original is not None and original["source"]["format"] in {".xlsx", ".xlsm", ".xls"} and inspect_text_window(original, area).supports(written_only=written_only)

    def search_inputs(self, version: str):
        return (self.original(version), self._group) if self._group is not None and version in self._paths else None

    def table_original(self, version: str):
        from audit.tools.carrier_proofs import DOCX_TABLE_FORMATS

        path = self._paths.get(version)
        return self.original(version) if path and path.suffix.lower() in DOCX_TABLE_FORMATS else None

    def locator_exists(self, version: str, locator: Locator) -> bool:
        path = self._paths.get(version)
        if path is None:
            return False
        if isinstance(locator, FileSpan):
            return True
        if path.suffix.lower() in _IMAGE_SUFFIXES:
            return isinstance(locator, PdfPage) and locator.page == 1 and locator.region is None
        if isinstance(locator, PdfPage):
            return self._read_pdf_page(version, locator, read_text=False) is not None
        original = self._structure(version)
        if original is None:
            return False
        fmt = original["source"]["format"]
        if isinstance(locator, PdfBlock):
            pages = original.get("pages", ())
            return fmt == ".pdf" and 1 <= locator.page <= len(pages) and 1 <= locator.block <= len(pages[locator.page - 1].get("blocks", ()))
        if isinstance(locator, PdfCell):
            from audit.evidence import resolve

            try:
                resolve(original, locator)
                return True
            except ValueError:
                return False
        if isinstance(locator, (ExcelSheet, ExcelCell, ExcelRange)):
            if fmt not in {".xlsx", ".xlsm", ".xls"}:
                return False
            tables = [table for table in original.get("tables", ()) if table["id"] == locator.sheet]
            if len(tables) != 1:
                return False
            if isinstance(locator, ExcelSheet):
                return True
            table = tables[0]
            max_rows, max_cols = max(1, int(table["rows"])), max(1, int(table["cols"]))
            if isinstance(locator, ExcelCell):
                row, col = self._coord(locator.cell)
                return 1 <= row <= max_rows + 1 and 1 <= col <= max_cols + 1
            r1, c1 = self._coord(locator.start)
            r2, c2 = self._coord(locator.end)
            return 1 <= r1 <= r2 <= max_rows + 1 and 1 <= c1 <= c2 <= max_cols + 1
        if isinstance(locator, WordParagraph):
            return fmt == ".docx" and 1 <= locator.paragraph <= len(original.get("paragraphs", ()))
        if isinstance(locator, WordCell):
            if fmt != ".docx":
                return False
            tables = [table for table in original.get("tables", ()) if table["id"] == f"table:{locator.table}"]
            return len(tables) == 1 and 1 <= locator.row <= int(tables[0]["rows"]) and 1 <= locator.column <= int(tables[0]["cols"])
        return False

    def __call__(self, version: str, locator: Locator) -> str | None:
        from audit.evidence import resolve

        if isinstance(locator, PdfPage):
            return self._read_pdf_page(version, locator, read_text=True)
        original = self._structure(version)
        if original is None:
            return None
        if isinstance(locator, (ExcelCell, ExcelRange)) and original["source"]["format"] in {".xlsx", ".xlsm", ".xls"}:
            tables = [table for table in original.get("tables", []) if table["id"] == locator.sheet]
            if len(tables) != 1:
                return None
            table = tables[0]
            max_rows, max_cols = max(1, int(table["rows"])), max(1, int(table["cols"]))
            if isinstance(locator, ExcelCell):
                row, col = self._coord(locator.cell)
                if (row > table["rows"] or col > table["cols"]) and row <= max_rows + 1 and col <= max_cols + 1:
                    if any(visual.get("placement") == "sheet" for visual in table.get("visual_evidence", ())):
                        return None
                    return ""
            else:
                r1, c1 = self._coord(locator.start)
                r2, c2 = self._coord(locator.end)
                if r1 <= r2 <= max_rows and c1 <= c2 <= max_cols and (r2 - r1 + 1) * (c2 - c1 + 1) > 4096:
                    return _OVERSIZED_RANGE_SENTINEL
        observed = resolve(original, locator)
        if not observed.known:
            return None
        separator = "\0" if isinstance(locator, ExcelRange) else "\n"
        return separator.join(observed.values)


def proof_text_reader(paths: Mapping[str, Path], *, group: GroupContextInput | None = None, cache_originals: bool = False) -> _ProofTextReader:
    return _ProofTextReader(paths, group, cache_originals=cache_originals)


def scalar_location(locator: Locator) -> bool:
    return isinstance(locator, (ExcelCell, PdfCell, WordCell)) or isinstance(locator, PdfPage) and locator.region is not None and None not in locator.region


def _field_value(original: str, inline_label: FieldLabel | None) -> str | None:
    return inline_field_value(original, inline_label) if inline_label is not None else original


def _checkpoint_readable(check: TargetCheckpoint, original: str) -> bool:
    value = _field_value(original, check.inline_label)
    if value is None:
        return False
    if isinstance(check.expect, InSetExpect) and check.expect.exempts(value):
        return True
    return not isinstance(check.expect, (BoundsCriterion, InSetExpect)) or check.expect.evaluate(value) is not None


def _relation_operand_matches(comparison: ValueComparison, value: str, source: EvidenceSource, label: FieldLabel | None, originals: Mapping[EvidenceSource, str]) -> bool:
    # A specification and a containment test both take complete field readings as operands.
    if label is not None or comparison in (ValueComparison.SPECIFICATION, ValueComparison.NORMALIZED_CONTAINMENT):
        text = originals.get(source, source.excerpt) if scalar_location(source.locator) or isinstance(source.locator, WordParagraph) else source.excerpt
        reading = _field_value(text, label)
        return reading is not None and reading.strip() == value.strip()
    return source.kind != "structure" or _contains_excerpt(value, source.excerpt)


def _actual_matches_source(point: TargetDefect, original: str | None) -> bool:
    if point.inline_label is not None:
        return _field_value(original if original is not None else point.source.excerpt, point.inline_label) == point.actual.strip()
    actual = point.actual.strip()
    excerpt = point.source.excerpt.strip()
    if excerpt and original is not None and scalar_location(point.source.locator):
        excerpt = original.strip()
    if actual == excerpt:
        return True
    if isinstance(point.expect, InBoundsExpect) and point.expect.value is not None and point.expect.is_violated_by(excerpt):
        return point.expect.is_violated_by(actual) and actual == str(point.expect.value)
    witness_text = original if original is not None and original not in ("\0", _OVERSIZED_RANGE_SENTINEL) else point.source.excerpt
    lines = witness_text.splitlines()
    if actual:
        if actual not in point.source.excerpt:
            return False
        return any((split := re.search(r"[:：]", line)) is not None and bool(line[: split.start()].strip()) and line[split.end() :].strip() == actual for line in lines)
    if not excerpt:
        return False
    if isinstance(point.source.locator, ExcelCell) and len(lines) <= 1:
        return False
    field_key = compact(point.field)
    for line in lines:
        split = re.search(r"[:：]", line)
        if split is None or line[split.end() :].strip():
            continue
        label_key = compact(line[: split.start()])
        if label_key and (not field_key or field_key in label_key or label_key in field_key):
            return True
    return False


def _reopen_witnesses(proof: ClauseProof, questioned: Mapping[tuple[str, str, Locator], tuple[UnreadGap | RuleGap, str | None]], witness_slots: set[tuple[str, str, Locator]]) -> ClauseProof:
    """Recompute the frozen composition with the cited witnesses in question."""
    if operator := proof.branch_proof():
        branches = []
        for child in operator.branches:
            if isinstance(operator, AnyOf) and proof.status == "PASS" and child.status != "PASS":
                branches.append(child)
            else:
                branches.append(_reopen_witnesses(child, questioned, witness_slots))
        return operator.compose(tuple(branches))
    sources = [s for outcome in proof.outcomes for s in outcome_sources(outcome)]
    witness_slots.update(s.location_key for s in sources)
    if proof.status == "PASS":
        for source in sources:
            if entry := questioned.get(source.location_key):
                gap, original = entry
                if not source.excerpt.strip() or source.excerpt.strip() != original:
                    return ClauseProof(outcomes=(Undetermined(gap=gap),))
    return proof


def _review_gap_errors(
    proof: ClauseProof,
    baseline: ClauseProof,
    targets: Mapping[str, TargetCheckpoint],
    relations: Mapping[str, RelationCheckpoint],
    originals: Mapping[EvidenceSource, str],
    read: Callable[[str, Locator], str | None] | None,
) -> list[str]:
    """A gap must concern an obligation of this clause and its own original inputs."""
    gaps = [p for p in proof.proof_points() if isinstance(p, (UnreadGap, RuleGap, BlockedGap))]
    if proof.status == "UNABLE" and not gaps:
        # A scope count or a question does not itself establish an unread fact.
        return ["review_gap_missing"]
    if not gaps:
        return []

    # Freeze each supporting value along with its role in this checkpoint.
    inputs = {c.point_id: {s.location_key: s.excerpt for s in c.supporting_sources()} for c in targets.values()}
    for pair in relations.values():
        inputs[pair.point_id] = {pair.left_source.location_key: pair.left_value, pair.right_source.location_key: pair.right_value}
    target_slots = {key: c.location_key for key, c in targets.items()}
    frozen_points = baseline.proof_points()
    independent = independent_gap_ids(baseline)
    frozen_unread = [(point, ids) for point in frozen_points if isinstance(point, UnreadGap) and point.point_id not in independent and (ids := _gap_covered_target_ids(point, targets))]
    checkpoint_slots = set(target_slots.values()).union(*(set(fields) for fields in inputs.values()))
    other_slots = {s.location_key for s in baseline.cited_sources()} - checkpoint_slots
    # A clarification may question what a readable value means. In a composition
    # it reopens only the branches whose evidence the question cites.
    clarifications = [gap for gap in gaps if isinstance(gap, RuleGap) and gap.mode == "clarify" and baseline.branch_proof()]
    locations: dict[tuple[str, str, Locator], tuple[UnreadGap | RuleGap, str | None]] = {
        s.location_key: (gap, originals.get(s, "").strip() if s.location_key not in checkpoint_slots and s.kind == "structure" and scalar_location(s.locator) else None)
        for gap in gaps
        if isinstance(gap, UnreadGap) and gap not in frozen_points
        for s in gap.sources
    }
    locations.update((s.location_key, (gap, None)) for gap in clarifications for s in gap.sources)
    witness_slots: set[tuple[str, str, Locator]] = set()
    remaining_pass = False
    if locations:
        remaining_pass = baseline.status == "PASS" and _reopen_witnesses(baseline, locations, witness_slots).status == "PASS"
        if baseline.status != "PASS":
            witness_slots.update(other_slots)

    def frozen_region(source: EvidenceSource, regions: Iterable[EvidenceSource], covered: frozenset[str]) -> bool:
        if any(source_covers(outer, source) for outer in regions):
            return True
        if not isinstance(area := source.locator, ExcelRange):
            return False
        # A narrower rectangular gap can span two previously separate regions.
        top, left = coordinate_to_tuple(area.start)
        bottom, right = coordinate_to_tuple(area.end)
        sites = {check.locator for key in covered if isinstance((check := targets[key]).locator, ExcelCell) and _source_covers_checkpoint(source, check)}
        return len(sites) == (bottom - top + 1) * (right - left + 1)

    errors = []
    for gap in gaps:
        if gap in frozen_points:
            continue
        if isinstance(gap, BlockedGap) or isinstance(gap, RuleGap) and gap.mode == "review":
            # The frozen program assigns dependencies and explicit manual decisions.
            errors.append("unbound_review_obligation")
            continue
        key = gap.point_id
        if key not in inputs:
            # A mixed clause may include a separate visual or scope obligation.
            if isinstance(gap, UnreadGap):
                covered = _gap_covered_target_ids(gap, targets)
                matching = [(old, ids) for old, ids in frozen_unread if old.merge_scope == gap.merge_scope and old.reason == gap.reason and covered & ids]
                if (
                    covered
                    and covered <= {cid for _, ids in matching for cid in ids}
                    and all(frozen_region(source, (outer for old, _ in matching for outer in old.sources), covered) for source in gap.sources)
                ):
                    for cid in covered:
                        check = targets[cid]
                        version, kind, locator = check.location_key
                        if kind != "structure" or not scalar_location(locator):
                            continue
                        original = originals.get(EvidenceSource(file_version_id=version, kind="structure", locator=locator))
                        if original is None and read is not None:
                            try:
                                original = read(version, locator)
                            except (OSError, ValueError):
                                original = None
                        if original is not None and _checkpoint_readable(check, original):
                            errors.append("checkpoint_readable")
                    continue
                sites = {s.location_key for s in gap.sources}
                if not sites or not sites <= witness_slots - checkpoint_slots:
                    errors.append("unbound_review_obligation")
            elif (targets or relations) and other_slots.isdisjoint(s.location_key for s in gap.sources):
                errors.append("unbound_review_obligation")
            continue
        if not isinstance(gap, UnreadGap):
            errors.append("unbound_review_obligation")
            continue
        cited = [s for s in gap.sources if s.location_key == target_slots.get(key) or s.location_key in inputs[key]]
        if not cited:
            errors.append("gap_checkpoint_mismatch")
            continue
        for source in cited:
            original = originals.get(source)
            if original is None:
                break
            if source.location_key == target_slots.get(key):
                check = targets[key]
                if not scalar_location(check.locator) or not _checkpoint_readable(check, original):
                    break
            else:
                expected = inputs[key][source.location_key]
                if not expected.strip() or not _contains_excerpt(expected, original):
                    break
        else:
            errors.append("checkpoint_readable")
    if not errors and remaining_pass and proof.status == "UNABLE" and all(isinstance(gap, UnreadGap) or gap in clarifications for gap in gaps):
        errors.append("review_witness_still_valid")
    return errors


def _source_covers_checkpoint(source: EvidenceSource, check: TargetCheckpoint) -> bool:
    return source.file_version_id == check.file_version_id and source.kind == check.source_kind and locator_covers(source.locator, check.locator)


def _gap_covered_target_ids(gap: UnreadGap, targets: Mapping[str, TargetCheckpoint]) -> frozenset[str]:
    if gap.structural or not gap.sources:
        return frozenset()
    if check := targets.get(gap.point_id):
        locations = {check.location_key, *(s.location_key for s in check.supporting_sources())}
        return frozenset((gap.point_id,)) if all(s.location_key in locations for s in gap.sources) else frozenset()
    covered: set[str] = set()
    for source in gap.sources:
        members = {key for key, c in targets.items() if _source_covers_checkpoint(source, c)}
        if not members:
            return frozenset()
        covered.update(members)
    return frozenset(covered)


def _gap_has_checkpoint(gap: UnreadGap, targets: Mapping[str, TargetCheckpoint], relations: Mapping[str, RelationCheckpoint]) -> bool:
    if pair := relations.get(gap.point_id):
        locations = {pair.left_source.location_key, pair.right_source.location_key}
        return all(s.location_key in locations for s in gap.sources)
    return bool(_gap_covered_target_ids(gap, targets))


def _pending_targets(gap: UnreadGap, remaining: Collection[str], targets: Mapping[str, TargetCheckpoint]) -> tuple[UnreadGap, ...]:
    return tuple(
        UnreadGap(
            point_id=key,
            scope_label=check.field,
            reason=gap.reason,
            sources=(EvidenceSource(file_version_id=check.file_version_id, kind=check.source_kind, locator=check.locator),),
            merge_scope=check.merge_scope,
        )
        for key, check in targets.items()
        if key in remaining
    )


def _coverage_unit(check: TargetCheckpoint) -> tuple[object, ...]:
    loc = check.locator
    if isinstance(loc, ExcelCell):
        return check.file_version_id, loc.sheet, coordinate_to_tuple(loc.cell)[0]
    if isinstance(loc, PdfCell):
        return check.file_version_id, loc.page, loc.row
    if isinstance(loc, WordCell):
        return check.file_version_id, loc.table, loc.row
    return check.location_key


def _review_coverage(
    baseline: ClauseProof,
    proposed: ClauseProof,
    targets: Mapping[str, TargetCheckpoint],
    relations: Mapping[str, RelationCheckpoint],
) -> tuple[ReadScope | None, bool]:
    """Carry every unexamined unit forward until a verified outcome accounts for its frozen operands."""

    def named_witnesses(proof: ClauseProof) -> Counter[tuple[str, tuple[EvidenceSource, ...]]]:
        # Only a new execution of the obligation can change its ordered operands.
        return Counter((o.point_id, o.witnesses) for o in proof.outcomes if isinstance(o, Met) and o.point_id is not None)

    obligations = {key: frozenset((c.location_key,)) for key, c in targets.items()}
    for key, pair in relations.items():
        obligations[key] = frozenset(s.location_key for s in (pair.left_source, pair.right_source))
    witnesses = {s.location_key for outcome in proposed.outcomes if isinstance(outcome, (Met, NotApplicable, Violated)) for s in outcome_sources(outcome)}
    points = proposed.proof_points()
    pending_ids = {p.point_id for p in points if isinstance(p, (UnreadGap, RuleGap, BlockedGap))}
    frozen = baseline.scope
    independent = independent_gap_ids(baseline)
    current = tuple(dict.fromkeys((*(p for p in points if isinstance(p, UnreadGap)), *(proposed.scope.unread if proposed.scope else ()))))
    gaps = tuple(dict.fromkeys((*(p for p in baseline.proof_points() if isinstance(p, UnreadGap)), *(frozen.unread if frozen else ()))))
    bindings = {g: _gap_covered_target_ids(g, targets) for g in (*gaps, *current) if g.point_id not in independent}
    pending = {key for gap in current for key in bindings.get(gap, ())}
    closed = {key: sites for key, sites in obligations.items() if key not in pending_ids and key not in pending and sites <= witnesses}
    covered = named_witnesses(baseline) == named_witnesses(proposed) and all(
        gap in current
        or (gap.point_id in relations and _gap_has_checkpoint(gap, targets, relations) and (gap.point_id in closed or gap.point_id in pending_ids))
        or ((ids := bindings.get(gap)) is not None and bool(ids) and ids <= closed.keys() | pending)
        for gap in gaps
    )
    if frozen is None:
        if proposed.scope is None:
            return None, covered
        # Without a search receipt the only enumerable sites are the program's frozen operands.
        sites = {site for group in obligations.values() for site in group}
        return ReadScope(total=len(sites), checked=len(sites & witnesses)), covered
    remaining: list[UnreadGap] = []
    units: dict[tuple[object, ...], set[str]] = {}
    for gap in frozen.unread:
        if ids := bindings.get(gap):
            for key in ids:
                units.setdefault(_coverage_unit(targets[key]), set()).add(key)
            if ids.isdisjoint(closed):
                remaining.append(gap)
            elif outstanding := ids - closed.keys():
                remaining.extend(_pending_targets(gap, outstanding, targets))
        elif gap.point_id in relations and _gap_has_checkpoint(gap, targets, relations):
            units.setdefault(tuple(obligations[gap.point_id]), set()).add(gap.point_id)
            if gap.point_id not in closed:
                remaining.append(gap)
        else:
            remaining.append(gap)
    completed = sum(keys <= closed.keys() for keys in units.values())
    scope = frozen.model_copy(update={"checked": min(frozen.total, frozen.checked + completed), "unread": tuple(dict.fromkeys(remaining))})
    return aggregate_unread_gaps(proposed.model_copy(update={"scope": scope})).scope, covered


class ScalarObservation(Artifact):
    point_id: str
    excerpt: str


class PairObservation(Artifact):
    point_id: str
    left_excerpt: str
    right_excerpt: str


def review_checkpoints(baseline: ClauseProof) -> tuple[dict[str, TargetCheckpoint], dict[str, RelationCheckpoint]]:
    """The same frozen operands drive the reviewer's instructions and host verification."""
    targets = {c.point_id: c for c in baseline.required_target_checks()}
    relations = {c.point_id: c for c in baseline.relation_checks}
    for point in baseline.proof_points():
        if isinstance(point, ConflictDefect):
            relations.setdefault(point.point_id, point.checkpoint())
    return targets, relations


def review_observations(
    baseline: ClauseProof,
    observations: Sequence[ScalarObservation | PairObservation],
    read: Callable[[str, Locator], str | None],
) -> ClauseProof:
    """Only the frozen checkpoint supplies the site, roles and comparison."""
    from audit.tools.audit_ir import Read, check_scalar

    targets, relations = review_checkpoints(baseline)
    changed = {o.point_id for o in observations}
    if not changed or len(changed) != len(observations):
        raise ValueError("invalid_observation_set")

    def original(site: tuple[str, str, Locator], excerpt: str) -> EvidenceSource:
        version, kind, locator = site
        if kind != "structure" or not scalar_location(locator):
            raise ValueError("unbound_review_obligation")
        value = read(version, locator)
        if value is None and isinstance(locator, ExcelCell) and (error := getattr(read, "excel_error", None)):
            value = error(version, locator)
        if value is None:
            raise ValueError("locator_not_in_original")
        if value != excerpt:
            raise ValueError("excerpt_mismatch")
        return EvidenceSource(file_version_id=version, kind="structure", locator=locator, excerpt=excerpt)

    outcomes: list[PointOutcome] = []
    replaced: set[tuple[str, str, Locator]] = set()
    independent = independent_gap_ids(baseline) | relations.keys()

    def residual(gap: UnreadGap) -> tuple[UnreadGap, ...]:
        if gap.point_id in independent:
            return () if gap.point_id in changed else (gap,)
        covered = _gap_covered_target_ids(gap, targets)
        remaining = covered - changed
        return (gap,) if remaining == covered else _pending_targets(gap, remaining, targets)

    for observation in observations:
        key = observation.point_id
        if isinstance(observation, ScalarObservation) and key in targets and key not in relations:
            target = targets[key]
            source = original(target.location_key, observation.excerpt)
            actual = _field_value(observation.excerpt, target.inline_label)
            if actual is None:
                raise ValueError("unread_operand")
            result = check_scalar(
                Read(actual, source, next(iter(target.unit_sources), None), target.inline_label),
                target.expect,
                point_id=key,
                field=target.field,
                rule_quote=target.rule_quote,
                merge_scope=target.merge_scope,
            )
            outcomes.extend(result.outcomes)
            replaced.add(target.location_key)
        elif isinstance(observation, PairObservation) and key in relations and key not in targets:
            relation = relations[key]
            left, right = relation.left_source, relation.right_source
            for excerpt, (value, frozen, label) in zip((observation.left_excerpt, observation.right_excerpt), relation.operands(), strict=True):
                if frozen.kind != "structure" or frozen.excerpt != excerpt:
                    raise ValueError("relation_operand_mismatch")
                raw = read(frozen.file_version_id, frozen.locator)
                if raw is None or not _contains_excerpt(excerpt, raw) or not _relation_operand_matches(relation.comparison, value, frozen, label, {frozen: raw}):
                    raise ValueError("relation_operand_mismatch")
            match = relation.evaluate()
            if match is None:
                raise ValueError("unread_operand")
            if match:
                outcomes.append(Met(witnesses=(left, right)))
            else:
                outcomes.append(Violated(defect=relation.violation()))
            replaced.update((left.location_key, right.location_key))
        else:
            raise ValueError("unbound_review_obligation")

    for prior in baseline.outcomes:
        if isinstance(prior, Met) and prior.point_id is not None:
            # A shared cell remains evidence for each independently checked obligation.
            outcomes.append(prior)
        elif isinstance(prior, (Met, NotApplicable)):
            keep = tuple(s for s in prior.witnesses if s.location_key not in replaced)
            if keep:
                outcomes.append(prior.model_copy(update={"witnesses": keep}))
        elif isinstance(prior, Violated):
            if prior.defect.point_id not in changed:
                outcomes.append(prior)
        elif isinstance(prior.gap, UnreadGap):
            outcomes.extend(Undetermined(gap=gap) for gap in residual(prior.gap))
        elif prior.gap.point_id not in changed:
            outcomes.append(prior)
    pending_scope = baseline.scope
    if pending_scope is not None:
        pending_scope = pending_scope.model_copy(update={"unread": tuple(dict.fromkeys(part for gap in pending_scope.unread for part in residual(gap)))})
    proof = aggregate_unread_gaps(baseline.model_copy(update={"outcomes": tuple(outcomes), "notes": (), "scope": pending_scope}))
    scope, covered = _review_coverage(baseline, proof, targets, relations)
    if not covered:
        raise ValueError("unresolved_review_obligation")
    return proof.model_copy(update={"scope": scope})


class ProofChecker:
    @staticmethod
    def verify_clause_proof(
        proof: ClauseProof,
        *,
        target_version: str,
        allowed_versions: Collection[str],
        rule_text: str,
        text_reader: Callable[[str, Locator], str | None] | None = None,
        review_of: ClauseProof | None = None,
        field_criteria: BoundObligation,
    ) -> ProofCheckResult:
        """Admit a whole clause only against its bound, executable obligation."""
        if not isinstance(field_criteria, BoundObligation):
            return ProofCheckResult(False, ("clause_obligation_required",))
        return ProofChecker.check_evidence(
            proof,
            target_version=target_version,
            allowed_versions=allowed_versions,
            rule_text=rule_text,
            text_reader=text_reader,
            review_of=review_of,
            field_criteria=field_criteria,
        )

    @staticmethod
    def check_evidence(
        proof: ClauseProof,
        *,
        target_version: str,
        allowed_versions: Collection[str],
        rule_text: str,
        text_reader: Callable[[str, Locator], str | None] | None = None,
        review_of: ClauseProof | None = None,
        field_criteria: ClauseCriteria | None = None,
        _whole_clause: bool = True,
    ) -> ProofCheckResult:
        # model_copy can bypass Pydantic validators. Revalidate all nested
        # values before checking their links to inputs and rules.
        try:
            proof = ClauseProof.model_validate(proof.model_dump(round_trip=True))
        except ValidationError as error:
            return ProofCheckResult(False, tuple(dict.fromkeys(item["msg"] for item in error.errors(include_input=False))))
        errors: list[str] = []
        if proof.status == "ERR":
            errors.append("invalid_proof_outcomes")
        if review_of is not None and (
            proof.image_readings != review_of.image_readings
            or proof.reconciled_scans != review_of.reconciled_scans
            or proof.text_readings != review_of.text_readings
            or proof.optical_fields != review_of.optical_fields
        ):
            errors.append("review_changed_frozen_observation")
        pending = proof.branch_proof() or proof.fact_evaluation
        if isinstance(pending, (AllOf, AnyOf)):
            projected = pending.compose(pending.branches)
            if (
                projected.status != proof.status
                or (projected.fact_evaluation is None) != (proof.fact_evaluation is None)
                or (projected.composition is None) != (proof.composition is None)
                or Counter(projected.outcomes) != Counter(proof.outcomes)
                or projected.scope != proof.scope
                or projected.fact_questions != proof.fact_questions
                or not set(projected.target_checks).issubset(proof.target_checks)
                or not set(projected.relation_checks).issubset(proof.relation_checks)
            ):
                errors.append("fact_branches_mismatch")
            if isinstance(pending, AnyOf) and pending.rule_quote not in rule_text:
                errors.append("rule_quote_not_in_clause")
            for branch in pending.branches:
                if branch.status == "ERR":
                    continue
                # Each child proves one branch. Only the whole-clause PASS must cover every mandatory field criterion.
                child = ProofChecker.check_evidence(
                    branch, target_version=target_version, allowed_versions=allowed_versions, rule_text=rule_text, text_reader=text_reader, field_criteria=field_criteria, _whole_clause=False
                )
                errors.extend(child.errors)
        points = proof.proof_points()
        if len({point.point_id for point in points}) != len(points):
            errors.append("duplicate_point_id")

        conditional_sources: tuple[EvidenceSource, ...] = ()
        if not isinstance(pending, (AllOf, AnyOf)) and proof.fact_questions:
            # A later answer can activate these defects without reopening the original.
            defects = tuple(q.when_false for q in proof.fact_questions if q.when_false is not None)
            if isinstance(pending, BooleanFactEvaluation):
                defects += tuple(pending.when_false.values())
            possible = ClauseProof(outcomes=tuple(Violated(defect=d) for d in defects))
            points = tuple(dict.fromkeys((*points, *defects)))
            question_sites = tuple(EvidenceSource(file_version_id=q.file_version_id, kind="visual", locator=q.locator) for q in proof.fact_questions)
            conditional_sources = (*possible.cited_sources(), *question_sites)

        blank_sources = {point.source for point in points if isinstance(point, TargetDefect) and not point.source.excerpt.strip()}
        originals_by_source: dict[EvidenceSource, str] = {}
        frozen_target_checks = review_of.required_target_checks() if review_of is not None else None
        checks = proof.target_checks if frozen_target_checks is None else frozen_target_checks
        supporting = tuple(source for check in checks for source in check.supporting_sources())
        comparisons = dict.fromkeys([c.expect for c in checks if isinstance(c.expect, EqualsExpect)] + [p.expect for p in points if isinstance(p, TargetDefect) and isinstance(p.expect, EqualsExpect)])
        location_only = proof.unread_locations().difference(conditional_sources, supporting)
        error_sources = proof.displayed_error_sources().difference(conditional_sources, supporting)
        exists_fn = getattr(text_reader, "locator_exists", None)
        error_fn = getattr(text_reader, "excel_error", None)
        for source in dict.fromkeys((*proof.cited_sources(), *conditional_sources, *supporting)):
            version, locator = source.file_version_id, source.locator
            if version not in allowed_versions:
                errors.append("source_version_not_frozen")
                continue
            if public_locator(locator) is None:
                errors.append("invalid_public_locator")
                continue
            if text_reader is None or isinstance(locator, FileSpan):
                continue
            try:
                if isinstance(locator, ExcelSheet) and source.kind == "structure" and source.excerpt:
                    errors.append("sheet_has_no_scalar_value")
                    continue
                if source.kind != "structure" or isinstance(locator, ExcelSheet):
                    exists = exists_fn(version, locator) if callable(exists_fn) else text_reader(version, locator) is not None
                    if not exists:
                        errors.append("locator_not_in_original")
                    continue
                if isinstance(locator, ExcelRange) and not source.excerpt and source not in location_only:
                    window = getattr(text_reader, "text_window", None)
                    if window is not None:
                        from audit.proofs import StepMarks

                        written_only = isinstance(field_criteria, BoundReport) and isinstance(field_criteria.criterion, StepMarks) and field_criteria.criterion.written_only
                        if not window(version, locator, written_only=written_only):
                            errors.append("locator_not_in_original")
                        continue
                original = text_reader(version, locator)
                if original is None:
                    if source in error_sources and callable(error_fn) and error_fn(version, locator) == source.excerpt:
                        continue
                    if source not in location_only or not callable(exists_fn) or not exists_fn(version, locator):
                        errors.append("locator_not_in_original")
                    continue
            except (OSError, ValueError):
                errors.append("locator_not_in_original")
                continue
            originals_by_source[source] = original
            if source in blank_sources:
                if original.strip():
                    errors.append("excerpt_mismatch")
            elif source.excerpt.strip() and not _contains_excerpt(source.excerpt, original):
                errors.append("excerpt_mismatch")

        relations = proof.relation_checks if review_of is None else review_of.relation_checks
        baseline_points = review_of.proof_points() if review_of is not None else ()
        if review_of is not None:
            relations = tuple(dict.fromkeys((*relations, *(p.checkpoint() for p in baseline_points if isinstance(p, ConflictDefect)))))
            if any(isinstance(p, (ScopeDefect, SupplyDefect, RuleGap, BlockedGap)) and p not in points for p in baseline_points):
                errors.append("unresolved_non_scalar_obligation")
        relation_by_id = {relation.point_id: relation for relation in relations}
        if len(relation_by_id) != len(relations):
            errors.append("duplicate_relation_checkpoint")
        if review_of is not None:
            frozen_authorities = {relation.point_id: relation.authority_side for relation in relations}
            if any(relation.authority_side != frozen_authorities.get(relation.point_id) for relation in proof.relation_checks):
                errors.append("relation_checkpoint_mismatch")
        reported_conflicts = {o.defect.point_id for o in proof.outcomes if isinstance(o, Violated) and isinstance(o.defect, ConflictDefect)}
        pending_relations = {o.gap.point_id for o in proof.outcomes if isinstance(o, Undetermined)}
        # An initial read can leave a comparison pending. A confirmed conflict needs its own finding.
        pending_relations.difference_update(p.point_id for p in baseline_points if isinstance(p, ConflictDefect))
        accounted_relations = reported_conflicts | pending_relations
        for relation in relations:
            matched = relation.evaluate()
            if matched is not True and (proof.status == "PASS" or relation.point_id not in accounted_relations):
                errors.append("relation_not_satisfied")
            for operand, source, label in relation.operands():
                if source.file_version_id not in allowed_versions or not _relation_operand_matches(relation.comparison, operand, source, label, originals_by_source):
                    errors.append("relation_operand_mismatch")
        if relations and proof.status == "NA":
            errors.append("mandatory_checkpoint_not_applicable")
        for expect in comparisons:
            authority = expect.authority_source
            if authority.kind == "structure" and isinstance(authority.locator, (ExcelCell, PdfCell, WordCell)):
                if expect.is_violated_by(originals_by_source.get(authority, authority.excerpt)):
                    errors.append("authority_value_mismatch")
            elif not _contains_excerpt(expect.authority_value, authority.excerpt):
                errors.append("authority_excerpt_mismatch")
        by_id = {check.point_id: check for check in checks}
        if len(by_id) != len(checks):
            errors.append("duplicate_checkpoint")
        for check in checks:
            if check.file_version_id != target_version or check.rule_quote not in rule_text:
                errors.append("checkpoint_not_in_clause")
            if isinstance(check.expect, EqualsExpect):
                authority = check.expect.authority_source
                if (authority.file_version_id, authority.locator) == (check.file_version_id, check.locator):
                    errors.append("target_and_authority_require_distinct_locations")
            if isinstance(check.expect, BoundsCriterion) and (operands := check.expect.operands) is not None:
                if check.source_kind != "structure" or not operands.belongs_to(target_version, check.locator):
                    errors.append("measurement_formula_operand_mismatch")
                if text_reader is not None and operands.bounds(originals_by_source) != (check.expect.lower, check.expect.upper):
                    errors.append("measurement_formula_bounds_mismatch")
        if isinstance(field_criteria, BoundObligation):
            from audit.clauses import verify_plan
            from audit.proofs import declared_fields

            if _whole_clause:
                table = isinstance(field_criteria, BoundReport)
                load = getattr(text_reader, "search_inputs", None)
                inputs = load(target_version) if load else None
                if inputs is None and table:
                    original = getattr(text_reader, "table_original", None)
                    doc = original(target_version) if original else None
                    if doc is not None:
                        inputs = (doc, GroupContextInput())
                if inputs is None:
                    errors.append("table_original_required" if table else "search_original_required")
                else:
                    derived = verify_plan(field_criteria, inputs[0], inputs[1], rule_text, review_of) if review_of is not None else None
                    if derived is None:
                        derived = verify_plan(field_criteria, inputs[0], inputs[1], rule_text, proof)
                    if derived is None:
                        errors.append("selected_field_mismatch" if table else "search_evidence_mismatch")
                    elif review_of is None:
                        proof = derived
            field_criteria = declared_fields(field_criteria)
        declarations = {field: value if isinstance(value, tuple) else (value,) for field, value in field_criteria.items()} if field_criteria is not None else None
        if declarations is not None:
            has_relation_criteria = any(isinstance(item, RelationCriterion) for values in declarations.values() for item in values)
            for relation in proof.relation_checks:
                if (has_relation_criteria or relation.authority_side is not None) and not any(
                    isinstance(item, RelationCriterion) and item.accepts(relation, target_version) for item in declarations.get(relation.left_role, ())
                ):
                    errors.append("relation_comparison_mismatch")
            declared_checks = [check for check in checks if check.field in declarations or isinstance(check.expect, (BoundsCriterion, FutureDatesExpect))]
            for check in declared_checks:
                available = (
                    item.criterion if isinstance(item, ConditionalCriterion) else item
                    for item in declarations.get(check.field, ())
                    if not isinstance(item, ConditionalCriterion) or item.rule_quote is None or item.rule_quote == check.rule_quote
                )
                observed = check.expect.declaration if isinstance(check.expect, BoundsCriterion) else check.expect
                if not any(observed == criterion for criterion in available):
                    errors.append("field_criterion_mismatch")
            # Conditional checks and formulas apply only to the rows selected by the frozen clause.
            required = {(field, item) for field, items in declarations.items() for item in items if isinstance(item, (NonEmptyExpect, InSetExpect, BoundsCriterion, FutureDatesExpect))}
            if _whole_clause and proof.status == "PASS" and required - {(c.field, c.expect) for c in declared_checks}:
                errors.append("missing_field_checkpoint")
        if frozen_target_checks is not None and proof.target_checks and proof.target_checks != tuple(frozen_target_checks):
            errors.append("checkpoint_mismatch")
        positive = proof.status in {"PASS", "NA"}
        if review_of is not None and positive:
            if not (by_id or relation_by_id) or any(isinstance(p, UnreadGap) and not _gap_has_checkpoint(p, by_id, relation_by_id) for p in baseline_points):
                errors.append("unbound_review_obligation")
        if review_of is not None:
            errors.extend(_review_gap_errors(proof, review_of, by_id, relation_by_id, originals_by_source, text_reader))
        reported_points = {p.point_id for p in points if isinstance(p, (TargetDefect, UnreadGap, RuleGap, BlockedGap))}
        independent = independent_gap_ids(proof) | relation_by_id.keys()
        for point in points:
            if isinstance(point, UnreadGap) and point.point_id not in independent:
                reported_points.update(_gap_covered_target_ids(point, by_id))
        # A new gap cannot discharge an existing counterexample. Re-read the same operand
        # and require a satisfying witness before retiring that defect.
        if review_of is not None and proof.status == "UNABLE":
            reported_points.difference_update(p.point_id for p in baseline_points if isinstance(p, TargetDefect))
        exemption_bases: dict[EvidenceSource, list[str]] = {}
        positive_checks = [c for c in checks if positive or c.point_id not in reported_points]
        if positive_checks or relations and proof.status == "PASS":
            witnesses_by_slot: dict[tuple[str, str, Locator], list[tuple[EvidenceSource, bool]]] = {}
            for outcome in proof.outcomes:
                if isinstance(outcome, (Met, NotApplicable)):
                    for source in outcome.witnesses:
                        witnesses_by_slot.setdefault(source.location_key, []).append((source, isinstance(outcome, NotApplicable)))
            for relation in relations if proof.status == "PASS" else ():
                for operand, source in ((relation.left_value, relation.left_source), (relation.right_value, relation.right_source)):
                    witnesses = witnesses_by_slot.get(source.location_key, ())
                    if not any(not exempt and _contains_excerpt(operand, witness.excerpt) for witness, exempt in witnesses):
                        errors.append("relation_witness_missing")
            any_met = False
            for check in positive_checks:
                witnesses = witnesses_by_slot.get(check.location_key, ())
                scalar = check.source_kind == "structure" and scalar_location(check.locator)
                if proof.status == "NA" and not (isinstance(check.expect, InSetExpect) and check.expect.exempt_tokens):
                    errors.append("mandatory_checkpoint_not_applicable")
                    continue
                satisfied = False
                for witness, exempt in witnesses:
                    value = _field_value(originals_by_source.get(witness, witness.excerpt) if scalar else witness.excerpt, check.inline_label)
                    if value is None or review_of is not None and not scalar:
                        continue
                    if exempt:
                        if isinstance(check.expect, InSetExpect) and check.expect.exempts(value):
                            satisfied = True
                            if review_of is not None:
                                exemption_bases.setdefault(witness, []).append(f"{check.field}的原件值「{value}」属于本条豁免范围")
                    elif check.accepts(value):
                        satisfied = any_met = True
                if not satisfied:
                    errors.append("checkpoint_not_satisfied")
            if review_of is not None and proof.status == "PASS" and positive_checks and not relations and not any_met:
                errors.append("checkpoint_not_satisfied")
        for point in points:
            if isinstance(point, (TargetDefect, ScopeDefect, RuleGap)) and point.rule_quote not in rule_text:
                errors.append("rule_quote_not_in_clause")
            if isinstance(point, TargetDefect):
                registered = by_id.get(point.point_id)
                declared = field_criteria is not None and (point.field in field_criteria or isinstance(point.expect, (InBoundsExpect, FutureDatesExpect)))
                if (declared or frozen_target_checks is not None or registered is not None) and registered != TargetCheckpoint.from_defect(point):
                    errors.append("target_checkpoint_mismatch")
                original = originals_by_source.get(point.source)
                if registered is not None and scalar_location(point.source.locator) and original is not None:
                    value = _field_value(original, registered.inline_label)
                    if value is None or not point.expect.is_violated_by(value):
                        errors.append("checkpoint_not_violated")
                if point.source.file_version_id != target_version:
                    errors.append("target_defect_wrong_version")
                if point.source.kind == "structure" and not _actual_matches_source(point, originals_by_source.get(point.source)):
                    errors.append("actual_excerpt_mismatch")
            elif review_of is not None and isinstance(point, (ScopeDefect, SupplyDefect)) and point not in baseline_points:
                errors.append("unbound_defect")
            elif isinstance(point, SupplyDefect):
                versions = set(point.checked_versions)
                if target_version not in versions or not versions <= set(allowed_versions):
                    errors.append("invalid_supply_checked_versions")
                if point.mode == "wrong_part" and not point.binds_part_pair(target_version, originals_by_source):
                    errors.append("wrong_part_source_mismatch")
            elif isinstance(point, ConflictDefect):
                declared_relation = relation_by_id.get(point.point_id)
                if (review_of is not None or declared_relation is not None or point.authority_side is not None) and (declared_relation is None or not declared_relation.binds(point)):
                    errors.append("relation_checkpoint_mismatch")
                if (
                    point.authority_side is not None
                    and declared_relation is not None
                    and declarations is not None
                    and "relation_comparison_mismatch" not in errors
                    and not any(isinstance(item, RelationCriterion) and item.accepts(declared_relation, target_version) for item in declarations.get(point.left_role, ()))
                ):
                    errors.append("relation_comparison_mismatch")
                for value, source, label in point.operands():
                    if not _relation_operand_matches(point.comparison, value, source, label, originals_by_source):
                        errors.append("conflict_excerpt_mismatch")

        if review_of is not None:
            scope, covered = _review_coverage(review_of, proof, by_id, relation_by_id)
            if not covered:
                errors.append("unresolved_review_obligation")
            # A reviewer supplies witnesses. The current finding describes what the host verified.
            outcomes: list[PointOutcome] = []
            for outcome in proof.outcomes:
                if isinstance(outcome, Met):
                    outcome = Met(point_id=outcome.point_id, witnesses=outcome.witnesses, summary="" if proof.status == "PASS" else "已核对所引原件")
                elif isinstance(outcome, NotApplicable):
                    bases = dict.fromkeys(basis for witness in outcome.witnesses for basis in exemption_bases.get(witness, ()))
                    if bases:
                        outcome = NotApplicable(witnesses=outcome.witnesses, basis="；".join(bases))
                    elif outcome not in review_of.outcomes:
                        errors.append("unbound_exemption_witness")
                outcomes.append(outcome)
            checked_proof = proof.model_copy(update={"outcomes": tuple(outcomes), "notes": (), "scope": scope, "target_checks": tuple(checks), "relation_checks": tuple(relations)})
            claimed = proof.scope
            if checked_proof.status != proof.status or claimed is not None and scope is not None and (claimed.total, claimed.checked) != (scope.total, scope.checked):
                errors.append("review_scope_mismatch")
            proof = checked_proof
        return ProofCheckResult(not errors, tuple(dict.fromkeys(errors)), proof if not errors else None)


def verify_fact_answer_proof(
    baseline: ClauseProof,
    answers: Mapping[str, object],
    *,
    target_version: str,
    allowed_versions: Collection[str],
    rule_text: str,
    text_reader: Callable[[str, Locator], str | None] | None = None,
) -> ProofCheckResult:
    # Answers are keyed by field within one original. Two distinct questions cannot share an answer.
    shown: dict[str, tuple[Locator, str]] = {}
    for question in baseline.fact_questions:
        if question.file_version_id == target_version and question.field in answers:
            identity = (question.locator, question.prompt)
            if shown.setdefault(question.field, identity) != identity:
                return ProofCheckResult(False, ("ambiguous_fact_question",))

    def verify(proof: ClauseProof) -> ProofCheckResult:
        return ProofChecker.check_evidence(proof, target_version=target_version, allowed_versions=allowed_versions, rule_text=rule_text, text_reader=text_reader)

    errors: list[str] = []

    def check_branch(branch: ClauseProof) -> None:
        errors.extend(verify(branch).errors)

    try:
        proof = baseline.with_confirmed_facts(target_version, answers, check_branch=check_branch)
    except ValueError as error:
        return ProofCheckResult(False, (str(error),))
    return ProofCheckResult(False, tuple(dict.fromkeys(errors))) if errors else verify(proof)


def _failed_proof(data: dict) -> None:
    data.update(
        status="ERR",
        suggestions="检查程序产出的证明未通过宿主核验。",
        proof=None,
        evidence=None,
        scope=None,
        empty_scope_basis=None,
        assertions_performed=None,
        fact_questions=[],
        fact_evaluation=None,
        clarifications=[],
        diagnostic_points=[{"kind": "execution_failed", "point_id": "execution", "sources": []}],
    )


def _validate_proof_result(
    data: dict,
    *,
    target: FrozenTarget,
    originals: Mapping[str, FrozenInput],
    rule_text: str,
    field_criteria: BoundObligation,
    text_reader: Callable[[str, Locator], str | None] | None,
    review_of: ClauseProof | None = None,
) -> list[str]:
    references = {target.file_version_id}
    try:
        proof = ClauseProof.model_validate(data["proof"])
    except ValidationError:
        _failed_proof(data)
        return sorted(references)

    checked = ProofChecker.verify_clause_proof(
        proof,
        target_version=target.file_version_id,
        allowed_versions=originals.keys(),
        rule_text=rule_text,
        text_reader=text_reader,
        review_of=review_of,
        field_criteria=field_criteria,
    )
    if checked.proof is None:
        _failed_proof(data)
        return sorted(references)
    proof = checked.proof
    sources = proof.cited_sources()
    if any(source.source_sha256 is not None and source.source_sha256 != originals[source.file_version_id].sha256 for source in sources):
        _failed_proof(data)
        return sorted(references)

    references.update(source.file_version_id for source in sources)
    for point in proof.proof_points():
        if isinstance(point, SupplyDefect):
            references.update(point.checked_versions)
    file_format = originals[target.file_version_id].filename.rsplit(".", 1)[-1].lower()
    fields = proof_result_fields(proof, source_format=file_format, clause_id=data["clause_id"], prepared=data.get("evidence"))
    data.update(fields, diagnostic_points=[])
    return sorted(references)


def validate_finding(
    raw: AuditResultItem | dict,
    *,
    target: FrozenTarget,
    originals: Mapping[str, FrozenInput],
    text_reader: Callable[[str, Locator], str | None] | None,
    clause_field_criteria: Mapping[str, BoundObligation],
    review_of: ClauseProof | None = None,
) -> dict:
    """Recompute a single bound finding. The caller owns batch coverage."""
    data = raw.model_dump(mode="json") if isinstance(raw, AuditResultItem) else dict(raw)
    clause = data.get("clause_id")
    if not isinstance(clause, str) or clause not in target.binding.entrypoints:
        raise ValueError("result_unknown_clause")
    if data.get("proof") is None and data.get("status") not in {"PASS", "NG", "UNABLE", "ERR", "NA"}:
        raise ValueError("invalid_result_status")
    if data.get("file_version_id", target.file_version_id) != target.file_version_id:
        raise ValueError("result_wrong_target")
    rule = next(row for row in target.rules["rules"] if row.get("id") == clause)
    rule_text = rule.get("rule_to_check") or ""
    if data.get("proof") is not None:
        if clause not in clause_field_criteria:
            raise ValueError("checker_obligation_mismatch")
        references = _validate_proof_result(
            data,
            target=target,
            originals=originals,
            rule_text=rule_text,
            text_reader=text_reader,
            field_criteria=clause_field_criteria[clause],
            review_of=review_of,
        )
    else:
        references = data.get("evidence_file_version_ids", [target.file_version_id])
    if not isinstance(references, (list, tuple)) or not references or any(value not in originals for value in references) or len(references) != len(set(references)):
        raise ValueError("result_invalid_file_reference")
    if data.get("proof") is None and data.get("status") != "ERR":
        _failed_proof(data)
        references = [target.file_version_id]
    override = data.pop("severity_override", None)
    if isinstance(override, Mapping) and not data.get("severity_reason"):
        data["severity_reason"] = override.get("reason")
    checked = AuditResultItem.model_validate({**data, "diagnostic_points": ()}).model_dump(mode="json")
    for source in (checked.get("evidence") or {}).get("sources") or []:
        if source["file_version_id"] not in references:
            raise ValueError("result_invalid_file_reference")
    checked = _graded(checked, rule)
    if checked["status"] == "ERR":
        checked["proof"] = None
        checked["diagnostic_points"] = [{"kind": "execution_failed", "point_id": "execution", "sources": []}]
    return {**checked, "file_version_id": target.file_version_id, "evidence_file_version_ids": list(references)}


def validate_results(
    results: Sequence[AuditResultItem | dict],
    *,
    target: FrozenTarget,
    inputs: Sequence[FrozenInput],
    text_reader: Callable[[str, Locator], str | None] | None = None,
    clause_field_criteria: Mapping[str, BoundObligation],
) -> dict:
    """Results are attributed by explicit clause ID and verified via ProofChecker."""
    if target.rules.get("checker_binding", target.binding.entrypoints) != target.binding.entrypoints:
        raise ValueError("checker_clause_binding_mismatch")
    if clause_field_criteria and clause_field_criteria.keys() != target.binding.entrypoints.keys():
        raise ValueError("checker_obligation_mismatch")
    originals = {item.file_version_id: item for item in inputs}
    if target.file_version_id not in {item.file_version_id for item in inputs if item.role == "target"}:
        raise ValueError("result_target_missing")
    by_clause: dict[str, dict] = {}
    for raw in results:
        finding = validate_finding(raw, target=target, originals=originals, text_reader=text_reader, clause_field_criteria=clause_field_criteria)
        clause = finding["clause_id"]
        if clause in by_clause:
            raise ValueError("duplicate_clause_result")
        by_clause[clause] = finding
    findings, coverage = [], []
    for clause in clause_ids(target.rules):
        mapped = clause in target.binding.entrypoints
        found = by_clause.get(clause)
        coverage.append({"file_version_id": target.file_version_id, "clause_id": clause, "coverage": "mapped" if mapped else "unsupported"})
        if found is not None:
            findings.append(found)
        elif mapped:
            findings.append(
                {
                    "file_version_id": target.file_version_id,
                    "clause_id": clause,
                    "status": "ERR",
                    "classification": "",
                    "item": "",
                    "priority": "",
                    "suggestions": "Checker returned no result.",
                    "diagnostic_points": [{"kind": "execution_failed", "point_id": "execution", "sources": []}],
                    "evidence_file_version_ids": [target.file_version_id],
                }
            )
    return {"findings": findings, "coverage": coverage}
