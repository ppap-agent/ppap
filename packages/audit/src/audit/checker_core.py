"""Suite-level coverage and immutable execution contracts, without Python MRO routing."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal

from pydantic import TypeAdapter, ValidationError

from audit.contracts import AuditResultItem, DiagnosticPoint, EvidenceSource, proof_result_fields
from audit.fact_questions import BooleanFactEvaluation
from audit.models import ExcelCell, FileSpan, Locator, public_locator
from audit.proofs import ClauseProof, ConflictDefect, EqualsExpect, RuleGap, ScopeDefect, SupplyDefect, TargetDefect, Undetermined, Violated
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
    valid, rejected = _parse_points(data.get("diagnostic_points", ()))
    return AuditResultItem.model_validate({**data, "diagnostic_points": valid, "diagnostic_rejected": rejected or data.get("diagnostic_rejected") is True}).model_dump(mode="json")


def _freeze_points(row: dict, references: Sequence[str], rule_text: str, target_version: str) -> None:
    """Accept only points supported by the *final* decision and this run's actual evidence."""
    points = row.get("diagnostic_points") or []
    observed = (row.get("evidence") or {}).get("sources") or []
    counts = Counter(point["point_id"] for point in points)
    valid_points = []
    structured_defect = False
    for point in points:
        kind = point["kind"]
        if kind in {"execution_failed", "diagnostic_unavailable"}:
            # Re-validation recomputes the host notice from validated business points.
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
    rejected = bool(row.get("diagnostic_rejected") or len(producer_points) != len(valid_points))
    if row["status"] == "ERR":
        valid_points.append({"kind": "execution_failed", "point_id": "execution", "sources": []})
    elif missing or rejected:
        valid_points.append({"kind": "diagnostic_unavailable", "point_id": "execution", "sources": []})
    row.update(
        diagnostic_points=valid_points,
        diagnostic_complete=bool(row.get("diagnostic_complete") and not rejected and not missing and row["status"] != "ERR"),
        diagnostic_rejected=rejected,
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
    """Normalize the public carrier and apply the same point rules used inside the executor."""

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
        "diagnostic_rejected": rejected or invalid,
        "diagnostic_complete": complete,
        "evidence": {"sources": [source.model_dump(mode="json") for source in observed]},
    }
    _freeze_points(row, references, rule_text, target)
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
        observed_v2: dict[EvidenceSource, dict] = {}
        raw_sources = semantic.get("sources")
        if isinstance(raw_sources, list):
            for source in raw_sources:
                if isinstance(source, dict) and source.get("file_version_id") in references:
                    try:
                        anchor = EvidenceSource.model_validate({key: source[key] for key in EvidenceSource.model_fields if key in source})
                        observed_v2[anchor] = source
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
            if result.proof is not None and result.proof.status == (finding.get("status") or "") and all(anchor in observed_v2 for anchor in result.proof.cited_sources()):
                checked_proof = result.proof
        except ValidationError:
            checked_proof = None
        if checked_proof is not None:
            for key in ("supply", "supply_needs", "field_findings", "diagnostic_points"):
                semantic.pop(key, None)
            semantic.update(
                rule_version_id=frozen[0] if declared and frozen is not None else "",
                clause_id=clause if isinstance(clause, str) else "",
                rule_text=rule_text,
                sources=list(observed_v2.values()),
                diagnostic_schema_version="2",
                clause_proof=checked_proof.model_dump(mode="json"),
                proof_points=[point.model_dump(mode="json") for point in checked_proof.proof_points()],
                diagnostic_complete=not (checked_proof.fact_questions or any(isinstance(outcome, Undetermined) for outcome in checked_proof.outcomes)),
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
    for key in ("supply", "supply_needs", "field_findings"):
        semantic.pop(key, None)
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


def _contains_excerpt(excerpt: str, original: str, locator: Locator) -> bool:
    if original == "\0":
        return False
    if isinstance(locator, ExcelCell):
        from audit.tools.read import decimal_value

        expected, found = decimal_value(excerpt), decimal_value(original)
        if expected is not None and found is not None:
            return expected == found
    return "".join(excerpt.split()) in "".join(original.split())


def _actual_matches_source(point: TargetDefect, original: str | None) -> bool:
    actual = point.actual.strip()
    excerpt = point.source.excerpt.strip()
    if actual == excerpt:
        return True
    if actual and isinstance(point.source.locator, ExcelCell):
        from audit.tools.read import decimal_value

        expected, found = decimal_value(actual), decimal_value(excerpt)
        if expected is not None and found is not None and expected == found:
            return True
    witness_text = original if original is not None and original != "\0" else point.source.excerpt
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
            if text_reader is None or source.kind != "structure" or isinstance(locator, FileSpan):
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
                elif source.excerpt.strip() and not _contains_excerpt(source.excerpt, original, locator):
                    errors.append("excerpt_mismatch")

        for point in points:
            if isinstance(point, (TargetDefect, ScopeDefect, RuleGap)) and point.rule_quote not in rule_text:
                errors.append("rule_quote_not_in_clause")
            if isinstance(point, TargetDefect):
                if point.source.file_version_id != target_version:
                    errors.append("target_defect_wrong_version")
                if point.source.kind == "structure" and not _actual_matches_source(point, originals_by_source.get(point.source)):
                    errors.append("actual_excerpt_mismatch")
                if isinstance(point.expect, EqualsExpect) and "".join(point.expect.authority_value.split()) not in "".join(point.expect.authority_source.excerpt.split()):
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
                    if source.kind == "structure" and not _contains_excerpt(value, source.excerpt, source.locator):
                        errors.append("conflict_excerpt_mismatch")

        return ProofCheckResult(not errors, tuple(dict.fromkeys(errors)), proof if not errors else None)


def verify_fact_answer_proof(
    evaluation: BooleanFactEvaluation,
    answers: Mapping[str, bool | str | None],
    *,
    target_version: str,
    allowed_versions: Collection[str],
    rule_text: str,
    text_reader: Callable[[str, Locator], str | None] | None = None,
) -> tuple[str, str, tuple[Violated, ...]]:
    status, reason, defects = evaluation.evaluate_proof(answers)
    if evaluation.file_version_id != target_version:
        return "ERR", "人工确认的事实不属于当前审核文件。", ()
    if not defects:
        return status, reason, ()
    outcomes = tuple(Violated(defect=defect) for defect in defects)
    result = ProofChecker.verify_clause_proof(ClauseProof(outcomes=outcomes), target_version=target_version, allowed_versions=allowed_versions, rule_text=rule_text, text_reader=text_reader)
    if not result.ok:
        return "ERR", "人工确认后的证明未通过宿主核验。", ()
    return status, reason, outcomes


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
        diagnostic_complete=False,
        diagnostic_rejected=False,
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
        diagnostic_complete=False,
        diagnostic_rejected=False,
    )
    return sorted(references)


def validate_results(
    results: Sequence[AuditResultItem | dict],
    *,
    target: FrozenTarget,
    inputs: Sequence[FrozenInput],
    text_reader: Callable[[str, Locator], str | None] | None = None,
) -> dict:
    """Results are attributed by explicit clause ID, never output position."""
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
        # Validate the existing product evidence format and retain its source refs.
        override = data.pop("severity_override", None)
        if isinstance(override, Mapping) and not data.get("severity_reason"):
            # Re-validating an already graded result reproduces the same override.
            data["severity_reason"] = override.get("reason")
        checked = _validated_item(data)
        for source in (checked.get("evidence") or {}).get("sources") or []:
            if source["file_version_id"] not in references:
                raise ValueError("result_invalid_file_reference")
        checked = _graded(checked, rule)
        if checked.get("proof") is None:
            _freeze_points(checked, references, rule_text, target.file_version_id)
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
