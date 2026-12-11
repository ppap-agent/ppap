"""Suite-level coverage and immutable execution contracts, without Python MRO routing."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from pydantic import TypeAdapter, ValidationError

from audit.contracts import AuditResultItem, DiagnosticPoint, EvidenceSource, proof_result_fields
from audit.fact_questions import BooleanFactEvaluation
from audit.models import ExcelCell, ExcelRange, FileSpan, Locator, PdfBlock, PdfCell, PdfPage, WordCell, WordParagraph, public_locator
from audit.proofs import ClauseProof, ConflictDefect, EqualsExpect, InBoundsExpect, Met, PointOutcome, RuleGap, ScopeDefect, SupplyDefect, TargetCheckpoint, TargetDefect, Violated
from audit.tools.compare import compact

_DIGEST = re.compile(r"^[a-f0-9]{64}$")
_ENTRYPOINT = re.compile(r"^[a-zA-Z_]\w*:[a-zA-Z_]\w*$")

# The non-secret identity of the models an operation froze.
MODEL_IDENTITY_KEYS = frozenset({"source", "provider", "model", "vision_model", "coding_model", "revision", "deployment"})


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


_DIAGNOSTIC = TypeAdapter(DiagnosticPoint)


def _parse_points(points: object) -> tuple[list[DiagnosticPoint], bool]:
    if not isinstance(points, (list, tuple)):
        return [], True
    valid: list[DiagnosticPoint] = []
    rejected = False
    for point in points:
        try:
            valid.append(_DIAGNOSTIC.validate_python(point))
        except ValidationError:
            rejected = True
    return valid, rejected


def _validated_item(data: dict) -> dict:
    """Preserve independent business findings when a producer returns malformed diagnostics."""
    valid, _ = _parse_points(data.get("diagnostic_points", ()))
    return AuditResultItem.model_validate({**data, "diagnostic_points": valid}).model_dump(mode="json")


def _freeze_points(row: dict, references: Sequence[str], rule_text: str, target_version: str, *, rejected: bool = False) -> None:
    """Historical Schema v1 read-only point freeze for persisted legacy findings."""
    points = row.get("diagnostic_points") or []
    observed = (row.get("evidence") or {}).get("sources") or []
    counts = Counter(point["point_id"] for point in points)
    valid_points = []
    structured_defect = False
    for point in points:
        kind = point["kind"]
        if kind in {"execution_failed", "diagnostic_unavailable"}:
            continue
        if kind in {"missing_document", "wrong_document"}:
            scope = point["checked_versions"]
            if not scope or target_version not in scope or len(scope) != len(set(scope)) or not set(scope) <= set(references):
                continue
        gap = kind in {"unread", "rule_underspecified", "blocked_by"}
        if counts[point["point_id"]] != 1 or not (row["status"] == "NG" or gap and row["status"] in {"UNABLE", "ERR"}):
            continue
        if point["kind"] in {"out_of_range", "rule_underspecified"} and point["rule_quote"] not in rule_text:
            continue
        for source in point["sources"]:
            version = source["file_version_id"]
            if source not in observed or version not in references:
                break
            if kind == "missing_required_field" and version != target_version:
                break
            if kind in {"missing_document", "wrong_document"} and version not in point["checked_versions"]:
                break
        else:
            if kind == "wrong_document" and not any(
                source["file_version_id"] != target_version and "".join(source["excerpt"].split()) == "".join(point["found_part_number"].split()) for source in point["sources"]
            ):
                continue
            valid_points.append(point)
            structured_defect |= not gap
    producer_points = [p for p in points if p["kind"] not in {"execution_failed", "diagnostic_unavailable"}]
    missing = (row["status"] == "NG" and not structured_defect) or (row["status"] == "UNABLE" and not valid_points)
    was_rejected = bool(rejected or len(producer_points) != len(valid_points))
    if row["status"] == "ERR":
        valid_points.append({"kind": "execution_failed", "point_id": "execution", "sources": []})
    elif missing or was_rejected:
        valid_points.append({"kind": "diagnostic_unavailable", "point_id": "execution", "sources": []})
    row.update(
        diagnostic_points=valid_points,
        diagnostic_complete=bool(row.get("diagnostic_complete") and not was_rejected and not missing and row["status"] != "ERR"),
    )


def freeze_projected_points(
    proposed: object,
    sources: object,
    *,
    references: Sequence[str],
    rule_text: str,
    target: str,
    status: str,
    complete: bool = False,
    rejected: bool = False,
) -> tuple[dict, list[dict]]:
    """Historical Schema v1 read-only point normalization for persisted legacy findings."""

    def witness(source: object) -> EvidenceSource | None:
        if not isinstance(source, dict) or source.get("file_version_id") not in references:
            return None
        try:
            return EvidenceSource.model_validate({key: source[key] for key in EvidenceSource.model_fields if key in source})
        except ValidationError:
            return None

    observed: dict[EvidenceSource, dict] = {}
    if isinstance(sources, list):
        for source in sources:
            if (anchor := witness(source)) is not None:
                observed[anchor] = source

    normalized = []
    if isinstance(proposed, (list, tuple)):
        for point in proposed:
            if not isinstance(point, dict) or not isinstance(point.get("sources"), (list, tuple)):
                rejected = True
                continue
            if point.get("kind") in ("diagnostic_unavailable", "execution_failed"):
                rejected |= point.get("kind") == "diagnostic_unavailable"
                continue
            anchors = [witness(source) for source in point["sources"]]
            if any(anchor is None or anchor not in observed for anchor in anchors):
                rejected = True
                continue
            normalized.append({**point, "sources": anchors})
    else:
        rejected = True
    parsed, invalid = _parse_points(normalized)
    row: dict[str, Any] = {
        "status": status,
        "diagnostic_points": [point.model_dump(mode="json", exclude_none=True) for point in parsed],
        "diagnostic_complete": complete,
        "evidence": {"sources": [source.model_dump(mode="json") for source in observed]},
    }
    _freeze_points(row, references, rule_text, target, rejected=rejected or invalid)
    row["diagnostic_points"] = [{**point, "sources": [observed[EvidenceSource.model_validate(anchor)] for anchor in point["sources"]]} for point in row["diagnostic_points"]]
    return row, list(observed.values())


def freeze_published_finding(finding: dict, *, references: Sequence[str], frozen_rules: Mapping[str, tuple[str, Mapping[str, str]]]) -> dict:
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
                        observed_v2[(anchor.file_version_id, anchor.kind, anchor.locator, anchor.excerpt)] = (anchor, source)
                    except ValidationError:
                        continue
        checked_proof: ClauseProof | None = None
        try:
            candidate = ClauseProof.model_validate(semantic["clause_proof"])
            result = ProofChecker.verify_clause_proof(
                candidate,
                target_version=target if isinstance(target, str) else "",
                allowed_versions=set(references),
                rule_text=rule_text,
            )
            if (
                result.proof is not None
                and result.proof.status == (finding.get("status") or "")
                and all(
                    (key := (anchor.file_version_id, anchor.kind, anchor.locator, anchor.excerpt)) in observed_v2 and observed_v2[key][0].source_sha256 in (None, anchor.source_sha256)
                    for anchor in result.proof.cited_sources()
                )
            ):
                checked_proof = result.proof
        except ValidationError:
            checked_proof = None
        if checked_proof is not None:
            for key_name in ("supply", "supply_needs", "field_findings", "diagnostic_points", "diagnostic_complete"):
                semantic.pop(key_name, None)
            semantic.update(
                rule_version_id=frozen[0] if declared and frozen is not None else "",
                clause_id=clause if isinstance(clause, str) else "",
                rule_text=rule_text,
                sources=[entry[1] for entry in observed_v2.values()],
                diagnostic_schema_version="2",
                clause_proof=checked_proof.model_dump(mode="json"),
                proof_points=[point.model_dump(mode="json") for point in checked_proof.proof_points()],
            )
            return {**finding, "locator": {**locator, "semantic": semantic}}

    had_invalid_v2 = "clause_proof" in semantic or semantic.get("diagnostic_schema_version") == "2"
    semantic.pop("clause_proof", None)
    semantic.pop("proof_points", None)
    proposed = semantic.get("diagnostic_points", ())
    bound = same_rule and semantic.get("diagnostic_schema_version") == "1"
    row, sources = freeze_projected_points(
        proposed if bound else (),
        semantic.get("sources") if same_rule else (),
        references=references,
        rule_text=rule_text,
        target=target if isinstance(target, str) else "",
        status=finding.get("status") or "",
        complete=bool(bound and semantic.get("diagnostic_complete") is True),
        rejected=bool((proposed and not bound) or had_invalid_v2),
    )
    if not same_rule:
        semantic = {"evidence_incomplete": True, **({"binding": semantic["binding"]} if isinstance(semantic.get("binding"), str) else {})}
    for legacy_key in ("supply", "supply_needs", "field_findings"):
        semantic.pop(legacy_key, None)
    semantic.update(
        rule_version_id=frozen[0] if declared and frozen is not None else "",
        clause_id=clause if isinstance(clause, str) else "",
        rule_text=rule_text,
        sources=sources,
        diagnostic_schema_version="1",
        diagnostic_complete=row["diagnostic_complete"],
        diagnostic_points=row["diagnostic_points"],
    )
    # Keep legacy reasoning, scope and history; a new remediation must only
    # consume the checked points above, never the recorded prose.
    return {**finding, "locator": {**locator, "semantic": semantic}}


class ProofVerificationError(ValueError):
    """A proof could not be verified against the frozen execution inputs."""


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

    def __init__(self, paths: Mapping[str, Path]) -> None:
        self._paths = paths

        @cache
        def structure(version: str) -> dict[str, Any] | None:
            path = paths.get(version)
            if path is not None and path.suffix.lower() not in _IMAGE_SUFFIXES:
                try:
                    from documents.original import Original

                    return Original(version, path).snapshot
                except Exception:
                    return None
            return None

        self._structure = structure

    @staticmethod
    def _coord(address: str) -> tuple[int, int]:
        from documents.table.address import col_number

        letters = "".join(ch for ch in address if ch.isalpha())
        digits = address[len(letters) :]
        return int(digits), col_number(letters)

    def _pdf_region_text(self, version: str, locator: PdfPage) -> str | None:
        import fitz

        path = self._paths.get(version)
        if path is None or locator.region is None:
            return None
        with fitz.open(path) as document:
            if not 1 <= locator.page <= len(document):
                return None
            page = document[locator.page - 1]
            page.set_rotation(0)
            left, top, right, bottom = locator.region
            rect = fitz.Rect(0 if left is None else left, 0 if top is None else top, page.rect.width if right is None else right, page.rect.height if bottom is None else bottom)
            if rect.is_empty or not page.rect.contains(rect):
                return None
            return str(page.get_text(clip=rect))

    def locator_exists(self, version: str, locator: Locator) -> bool:
        path = self._paths.get(version)
        if path is None:
            return False
        if isinstance(locator, FileSpan):
            return True
        if path.suffix.lower() in _IMAGE_SUFFIXES:
            return isinstance(locator, PdfPage) and locator.page == 1 and locator.region is None
        original = self._structure(version)
        if original is None:
            return False
        fmt = original["source"]["format"]
        if isinstance(locator, PdfPage):
            pages = original.get("pages", ())
            if fmt != ".pdf" or not 1 <= locator.page <= len(pages):
                return False
            return True if locator.region is None else self._pdf_region_text(version, locator) is not None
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
        if isinstance(locator, (ExcelCell, ExcelRange)):
            if fmt not in {".xlsx", ".xlsm", ".xls"}:
                return False
            tables = [table for table in original.get("tables", ()) if table["id"] == locator.sheet]
            if len(tables) != 1:
                return False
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

        original = self._structure(version)
        if original is None:
            return None
        if isinstance(locator, PdfPage):
            pages = original.get("pages", [])
            if original["source"]["format"] != ".pdf" or locator.page > len(pages):
                return None
            if locator.region is None:
                return str(pages[locator.page - 1]["text"])
            return self._pdf_region_text(version, locator)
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


def proof_text_reader(paths: Mapping[str, Path]) -> _ProofTextReader:
    return _ProofTextReader(paths)


def _actual_matches_source(point: TargetDefect, original: str | None) -> bool:
    actual = point.actual.strip()
    excerpt = point.source.excerpt.strip()
    if actual == excerpt:
        return True
    if isinstance(point.expect, InBoundsExpect) and point.expect.is_violated_by(excerpt):
        return True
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


class ProofChecker:
    @staticmethod
    def verify_clause_proof(
        proof: ClauseProof,
        *,
        target_version: str,
        allowed_versions: Collection[str],
        rule_text: str,
        text_reader: Callable[[str, Locator], str | None] | None = None,
        frozen_target_checks: Sequence[TargetCheckpoint] | None = None,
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
        points = proof.proof_points()
        if len({point.point_id for point in points}) != len(points):
            errors.append("duplicate_point_id")

        blank_sources = {point.source for point in points if isinstance(point, TargetDefect) and not point.source.excerpt.strip()}
        originals_by_source: dict[EvidenceSource, str] = {}
        for source in proof.cited_sources():
            version, locator = source.file_version_id, source.locator
            if version not in allowed_versions:
                errors.append("source_version_not_frozen")
                continue
            if public_locator(locator) is None:
                errors.append("invalid_public_locator")
                continue
            if text_reader is None or isinstance(locator, FileSpan):
                continue
            if source.kind != "structure":
                exists_fn = getattr(text_reader, "locator_exists", None)
                try:
                    exists = exists_fn(version, locator) if callable(exists_fn) else text_reader(version, locator) is not None
                except (OSError, ValueError):
                    exists = False
                if not exists:
                    errors.append("locator_not_in_original")
                continue
            try:
                original = text_reader(version, locator)
            except (OSError, ValueError):
                original = None
            if original is None:
                errors.append("locator_not_in_original")
            else:
                originals_by_source[source] = original
                if source in blank_sources:
                    if original.strip():
                        errors.append("excerpt_mismatch")
                elif source.excerpt.strip() and not _contains_excerpt(source.excerpt, original):
                    errors.append("excerpt_mismatch")

        checks = proof.target_checks if frozen_target_checks is None else frozen_target_checks
        by_id = {check.point_id: check for check in checks}
        if len(by_id) != len(checks):
            errors.append("duplicate_checkpoint")
        for check in checks:
            if check.file_version_id != target_version or check.rule_quote not in rule_text:
                errors.append("checkpoint_not_in_clause")
        if frozen_target_checks is not None and proof.target_checks and proof.target_checks != tuple(frozen_target_checks):
            errors.append("checkpoint_mismatch")
        if checks and proof.status == "PASS":
            witnesses_by_slot: dict[tuple[str, str, Locator], list[EvidenceSource]] = {}
            for outcome in proof.outcomes:
                if isinstance(outcome, Met):
                    for source in outcome.witnesses:
                        witnesses_by_slot.setdefault((source.file_version_id, source.kind, source.locator), []).append(source)
            for check in checks:
                witnesses = witnesses_by_slot.get((check.file_version_id, check.source_kind, check.locator), ())
                if frozen_target_checks is not None and (check.source_kind != "structure" or not isinstance(check.locator, (ExcelCell, WordCell))):
                    errors.append("checkpoint_not_satisfied")
                elif not any(check.accepts(originals_by_source.get(w, w.excerpt)) for w in witnesses):
                    errors.append("checkpoint_not_satisfied")
        for point in points:
            if isinstance(point, (TargetDefect, ScopeDefect, RuleGap)) and point.rule_quote not in rule_text:
                errors.append("rule_quote_not_in_clause")
            if isinstance(point, TargetDefect):
                registered = by_id.get(point.point_id)
                if (frozen_target_checks is not None or registered is not None) and registered != TargetCheckpoint.from_defect(point):
                    errors.append("target_checkpoint_mismatch")
                original = originals_by_source.get(point.source)
                if registered is not None and isinstance(point.source.locator, (ExcelCell, WordCell)) and original is not None:
                    if not point.expect.is_violated_by(original):
                        errors.append("checkpoint_not_violated")
                if point.source.file_version_id != target_version:
                    errors.append("target_defect_wrong_version")
                if point.source.kind == "structure" and not _actual_matches_source(point, originals_by_source.get(point.source)):
                    errors.append("actual_excerpt_mismatch")
                if isinstance(point.expect, EqualsExpect) and not _contains_excerpt(point.expect.authority_value, point.expect.authority_source.excerpt):
                    errors.append("authority_excerpt_mismatch")
            elif isinstance(point, SupplyDefect):
                versions = set(point.checked_versions)
                if target_version not in versions or not versions <= set(allowed_versions):
                    errors.append("invalid_supply_checked_versions")
                if point.mode == "wrong_part":
                    assert point.found_part_number is not None
                    if not any(
                        source.file_version_id != target_version and source.file_version_id in versions and "".join(point.found_part_number.split()) in "".join(source.excerpt.split())
                        for source in point.sources
                    ):
                        errors.append("wrong_part_source_mismatch")
            elif isinstance(point, ConflictDefect):
                for value, source in ((point.left_value, point.left_source), (point.right_value, point.right_source)):
                    if source.kind == "structure" and not _contains_excerpt(value, source.excerpt):
                        errors.append("conflict_excerpt_mismatch")

        if frozen_target_checks is not None:
            proof = proof.model_copy(update={"target_checks": tuple(frozen_target_checks)})
        return ProofCheckResult(not errors, tuple(dict.fromkeys(errors)), proof if not errors else None)


def verify_fact_answer_proof(
    evaluation: BooleanFactEvaluation,
    answers: Mapping[str, bool | str | None],
    *,
    target_version: str,
    allowed_versions: Collection[str],
    rule_text: str,
    pass_witnesses: Sequence[EvidenceSource] = (),
    require_proof: bool = False,
    text_reader: Callable[[str, Locator], str | None] | None = None,
) -> tuple[str, str, tuple[PointOutcome, ...]]:
    status, reason, defects = evaluation.evaluate_proof(answers)
    if evaluation.file_version_id != target_version:
        return "ERR", "人工确认的事实不属于当前审核文件。", ()
    if status == "UNABLE":
        return status, reason, ()
    if status == "PASS":
        if not pass_witnesses:
            if require_proof:
                return "UNABLE", "原件回答已保存；缺少可核验的原件定位证据，机器结果仍为 UNABLE。", ()
            return status, reason, ()
        outcomes: tuple[PointOutcome, ...] = (Met(witnesses=tuple(dict.fromkeys(pass_witnesses)), summary=reason),)
    else:
        if not defects:
            if require_proof:
                return "UNABLE", "原件回答已保存；本条款缺少绑定的结构化缺陷证明，机器结果仍为 UNABLE。", ()
            return status, reason, ()
        outcomes = tuple(Violated(defect=defect) for defect in defects)
    result = ProofChecker.verify_clause_proof(ClauseProof(outcomes=outcomes), target_version=target_version, allowed_versions=allowed_versions, rule_text=rule_text, text_reader=text_reader)
    if not result.ok or result.proof is None:
        return "ERR", "人工确认后的证明未通过宿主核验。", ()
    return status, reason, result.proof.outcomes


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
    text_reader: Callable[[str, Locator], str | None] | None,
) -> list[str]:
    references = {target.file_version_id}
    try:
        proof = ClauseProof.model_validate(data["proof"])
    except ValidationError:
        _failed_proof(data)
        return sorted(references)

    checked = ProofChecker.verify_clause_proof(proof, target_version=target.file_version_id, allowed_versions=originals.keys(), rule_text=rule_text, text_reader=text_reader)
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
    existing_suggestions = data.get("suggestions")
    existing_evidence = data.get("evidence")
    clause_id = data.get("clause_id") if isinstance(data.get("clause_id"), str) else None
    fields = proof_result_fields(proof, source_format=file_format, clause_id=clause_id)
    if isinstance(existing_evidence, Mapping):
        for key in ("required", "source_format", "prepared_format", "conversion_strategies", "diagnostics"):
            if key in existing_evidence:
                fields["evidence"][key] = existing_evidence[key]
    if isinstance(existing_suggestions, str) and existing_suggestions.startswith("深度复核订正"):
        fields["suggestions"] = existing_suggestions
    data.update(
        fields,
        diagnostic_points=[],
    )
    return sorted(references)


def validate_results(
    results: Sequence[AuditResultItem | dict],
    *,
    target: FrozenTarget,
    inputs: Sequence[FrozenInput],
    text_reader: Callable[[str, Locator], str | None] | None = None,
) -> dict:
    """Results are attributed by explicit clause ID and verified via ProofChecker."""
    originals = {item.file_version_id: item for item in inputs}
    if target.file_version_id not in {item.file_version_id for item in inputs if item.role == "target"}:
        raise ValueError("result_target_missing")
    by_clause: dict[str, dict] = {}
    for raw in results:
        data = raw.model_dump(mode="json") if isinstance(raw, AuditResultItem) else dict(raw)
        clause = data.get("clause_id")
        if not isinstance(clause, str) or clause not in target.binding.entrypoints:
            raise ValueError("result_unknown_clause")
        if clause in by_clause:
            raise ValueError("duplicate_clause_result")
        if data.get("proof") is None and data.get("status") not in {"PASS", "NG", "UNABLE", "ERR", "NA"}:
            raise ValueError("invalid_result_status")
        if data.get("file_version_id", target.file_version_id) != target.file_version_id:
            raise ValueError("result_wrong_target")
        rule = next(row for row in target.rules["rules"] if row.get("id") == clause)
        rule_text = rule.get("rule_to_check") or ""
        if data.get("proof") is not None:
            references = _validate_proof_result(data, target=target, originals=originals, rule_text=rule_text, text_reader=text_reader)
        else:
            references = data.get("evidence_file_version_ids", [target.file_version_id])
            if not isinstance(references, (list, tuple)) or not references or any(value not in originals for value in references) or len(references) != len(set(references)):
                raise ValueError("result_invalid_file_reference")
            if data.get("status") != "ERR":
                _failed_proof(data)
                references = [target.file_version_id]
        if not isinstance(references, (list, tuple)) or not references or any(value not in originals for value in references) or len(references) != len(set(references)):
            raise ValueError("result_invalid_file_reference")
        override = data.pop("severity_override", None)
        if isinstance(override, Mapping) and not data.get("severity_reason"):
            data["severity_reason"] = override.get("reason")
        checked = _validated_item(data)
        for source in (checked.get("evidence") or {}).get("sources") or []:
            if source["file_version_id"] not in references:
                raise ValueError("result_invalid_file_reference")
        checked = _graded(checked, rule)
        if checked["status"] == "ERR":
            checked["proof"] = None
            checked["diagnostic_points"] = [{"kind": "execution_failed", "point_id": "execution", "sources": []}]
        by_clause[clause] = {**checked, "file_version_id": target.file_version_id, "evidence_file_version_ids": list(references)}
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
