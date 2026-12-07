"""Thin adapter: current RoundWork ↔ bounded Deep spec, Deep result ↔ product findings."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from typing import Literal, cast

from audit.audits import REFERENCE, TARGET, RoundWork
from audit.contracts import DiagnosticPoint
from audit.models import public_locator

from agent.client import DeepError
from agent.protocol import DeepCoverage, DeepFinding, ExecuteRequest, ExecuteResponse, FrozenFile


def spec_from_work(work: RoundWork, executor: str, executor_revision: str, protocol_revision: str, *, checker_snapshot_digest: str = "") -> ExecuteRequest:
    if executor != "ppap-checker-core":
        raise DeepError("deep_executor_mismatch")
    files = []
    for item in work.inputs:
        if item.role not in {TARGET, REFERENCE}:
            raise DeepError("deep_input_invalid")
        files.append(
            FrozenFile(
                file_version_id=item.file_version_id,
                file_id=item.file_id,
                role=cast(Literal["target", "reference"], TARGET if item.role == TARGET else REFERENCE),
                filename=item.filename,
                sha256=item.sha256 or "",
                content_type=item.content_type or "",
                rule_version_id=item.rule_version_id,
                rule_title=item.rule_title,
                rule_body=item.rule_body,
                rule_execution=item.rule_execution,
                rule_source_file_version_id=item.rule_source_file_version_id,
            )
        )
    return ExecuteRequest(
        protocol_revision=protocol_revision,
        round_id=work.round_id,
        files=files,
        executor="ppap-checker-core",
        executor_revision=executor_revision,
        tenant_id=work.tenant_id,
        initiating_user_id=work.initiating_user_id,
        analysis_mode=cast(Literal["standard", "deep"], work.analysis_mode),
        checker_snapshot_digest=checker_snapshot_digest,
    )


def _fresh_question_id(base: str, used: set[str]) -> str:
    candidate = base
    number = 2
    while candidate in used:
        candidate = f"{base}:{number}"
        number += 1
    return candidate


def _question_source(source: object, known_versions: set[str]) -> dict | None:
    """Keep a question source only when its file belongs to this round and the locator is typed."""
    if not isinstance(source, dict):
        return None
    document_id = str(source.get("document_id") or "").strip()
    if document_id not in known_versions:
        return None
    locator = public_locator(source.get("locator"))
    if locator is None:
        return None
    excerpt = source.get("excerpt")
    return {"document_id": document_id, "locator": locator, "excerpt": excerpt[:500] if isinstance(excerpt, str) else ""}


def _merge_clarifications(results: list, file_version_id: str, existing: list[dict], known_versions: set[str]) -> list[dict]:
    """Project checker questions into the existing interpretation contract. This is not a trace proof."""
    used = {str(item.get("id") or "") for item in existing}
    produced: dict[str, dict] = {}
    for result in results:
        fallback = str(getattr(result, "clause_id", "") or "").strip()
        for raw in getattr(result, "clarifications", ()) or []:
            if not isinstance(raw, dict):
                continue
            qid = str(raw.get("id") or "").strip()
            question = str(raw.get("question") or "").strip()
            candidates = raw.get("candidates")
            raw_sources = raw.get("sources")
            raw_sources = raw_sources if isinstance(raw_sources, list) else []
            sources = [item for item in (_question_source(source, known_versions) for source in raw_sources) if item is not None]
            if not qid or not question or not isinstance(candidates, list) or len(candidates) < 2:
                continue
            clause_id = str(raw.get("clause_id") or fallback).strip()
            item = produced.get(qid)
            if item is not None and (item["question"] != question or item["candidates"] != candidates):
                qid = _fresh_question_id(f"{qid}:{clause_id or file_version_id or 'clause'}", used | set(produced))
                item = None
            if item is None:
                public_id = qid if qid not in used else _fresh_question_id(f"{qid}:{file_version_id or 'file'}", used | set(produced))
                item = {
                    "id": public_id,
                    "input_id": file_version_id,
                    "kind": "interpretation",
                    "question": question,
                    "document_ids": [file_version_id] if file_version_id else [],
                    "rule_ids": [clause_id] if clause_id else [],
                    "candidates": candidates,
                    "sources": list(sources),
                    "scope": {
                        "document_ids": [file_version_id] if file_version_id else [],
                        "rule_ids": [clause_id] if clause_id else [],
                        "rule_targets": [{"document_id": file_version_id, "rule_id": clause_id}] if file_version_id and clause_id else [],
                    },
                }
                produced[qid] = item
                used.add(public_id)
                continue
            if clause_id and clause_id not in item["rule_ids"]:
                item["rule_ids"].append(clause_id)
                item["scope"]["rule_ids"].append(clause_id)
                if file_version_id:
                    target = {"document_id": file_version_id, "rule_id": clause_id}
                    if target not in item["scope"]["rule_targets"]:
                        item["scope"]["rule_targets"].append(target)
            for source in sources:
                if source not in item["sources"]:
                    item["sources"].append(source)
    return list(produced.values())


def checker_response(
    spec: ExecuteRequest,
    executed: list[tuple[FrozenFile, list]],
    *,
    unsupported: frozenset[tuple[str, str]] = frozenset(),
    unavailable_sources: frozenset[str] = frozenset(),
    usage: dict[str, int] | None = None,
    usage_source: Literal["unknown", "provider", "controlled"] = "controlled",
) -> ExecuteResponse:
    """Map fixed checker results into the existing product response."""
    from audit.contracts import AuditResultItem

    findings: list[DeepFinding] = []
    rule_items: list[dict] = []
    clarifications: list[dict] = []
    file_facts = {item.file_version_id: (item.filename, item.role) for item in spec.files}
    frozen_sha256 = {item.file_version_id: item.sha256 for item in spec.files}
    locator_gap = False
    checked: list[str] = []
    unchecked = [f"{item.filename}（参考资料，不单独作完整审核）" for item in spec.files if item.role == "reference"]
    for target, raw_results in executed:
        if target.role != "target":
            raise DeepError("deep_input_invalid")
        clauses = (target.rule_body or {}).get("rules") or []
        if not isinstance(clauses, list) or not clauses:
            raise DeepError("deep_rules_empty")
        expected_ids = [str(clause.get("id") or "").strip() for clause in clauses if isinstance(clause, dict)]
        if any(not clause_id for clause_id in expected_ids):
            raise DeepError("deep_input_invalid")
        grouped: dict[str, list[AuditResultItem]] = {}
        unnamed: list[AuditResultItem] = []
        parsed_results: list[AuditResultItem] = []
        for raw in raw_results:
            result = raw if isinstance(raw, AuditResultItem) else AuditResultItem.model_validate(raw)
            parsed_results.append(result)
            clause_id = str(result.clause_id or "").strip()
            if not clause_id:
                unnamed.append(result)
                continue
            grouped.setdefault(clause_id, []).append(result)
        expected_counts: dict[str, int] = {}
        for clause_id in expected_ids:
            expected_counts[clause_id] = expected_counts.get(clause_id, 0) + 1
        consumed = {clause_id: 0 for clause_id in expected_counts}
        used_keys: set[str] = set()

        def unique_item_key(base: str) -> str:
            candidate = base
            number = 2
            while candidate in used_keys:
                candidate = f"{base}:{number}"
                number += 1
            used_keys.add(candidate)
            return candidate

        for clause in clauses:
            clause_id = str(clause.get("id") or "").strip()
            coverage_row = {
                "file_version_id": target.file_version_id,
                "filename": target.filename,
                "rule_version_id": target.rule_version_id,
                "rule_item_id": clause_id,
                "id": clause_id,
                "category": str(clause.get("category") or "客户规则"),
                "rule_to_check": clause.get("rule_to_check") or "",
            }
            if (target.file_version_id, clause_id) in unsupported:
                rule_items.append({**coverage_row, "coverage": "unsupported", "reason": "未登记检查程序，暂未检查。"})
                continue
            bucket = grouped.get(clause_id, [])
            index = consumed.get(clause_id, 0)
            consumed[clause_id] = index + 1
            matched_result = bucket[index] if index < len(bucket) else None
            status, suggestions, evidence_incomplete, sources = _checker_finding(matched_result, file_version_id=target.file_version_id, file_facts=file_facts, frozen_sha256=frozen_sha256)
            locator_gap = locator_gap or evidence_incomplete or not sources
            item_key = unique_item_key(f"{target.file_version_id}:rule:{clause_id}")
            semantic = {
                "rule_version_id": target.rule_version_id,
                "clause_id": clause_id,
                "rule_text": clause.get("rule_to_check") or "",
                "sources": sources,
                "verification_scope": "checker_execution",
            }
            if matched_result and matched_result.status == "UNABLE":
                semantic["fact_questions"] = [question.model_dump(mode="json") for question in matched_result.fact_questions if question.file_version_id == target.file_version_id]
                if matched_result.fact_evaluation is not None and matched_result.fact_evaluation.file_version_id == target.file_version_id:
                    semantic["fact_evaluation"] = matched_result.fact_evaluation.model_dump(mode="json")
            # Only an unfinished or failed clause can ask for another original.
            if matched_result and matched_result.status in {"UNABLE", "NG"}:
                obligations = []
                for need in (matched_result.supply, *matched_result.supply_needs):
                    if need is not None and need not in obligations:
                        obligations.append(need)
                if obligations:
                    semantic["supply"] = obligations[0].model_dump(mode="json", exclude_none=True)
                    if len(obligations) > 1:
                        semantic["supply_needs"] = [need.model_dump(mode="json", exclude_none=True) for need in obligations]
            if matched_result and status == "NG" and matched_result.field_findings:
                fields = []
                for point in matched_result.field_findings:
                    anchor = _public_source(point.checked_at, fallback_version=target.file_version_id, file_facts=file_facts, frozen_sha256=frozen_sha256)
                    # An evidence reference is not authority to edit another file.
                    if anchor is not None and anchor in sources and anchor["file_version_id"] == target.file_version_id:
                        fields.append({"kind": point.kind, "field": point.field, "locator": anchor["locator"]})
                if len(fields) == len(matched_result.field_findings):
                    semantic["field_findings"] = fields
            if matched_result and matched_result.diagnostic_points and status in {"NG", "UNABLE"}:
                points = _checked_diagnostic_points(
                    matched_result.diagnostic_points,
                    status=status,
                    target_version=target.file_version_id,
                    rule_text=str(semantic["rule_text"]),
                    cited=sources,
                    file_facts=file_facts,
                    frozen_sha256=frozen_sha256,
                )
                if points:
                    semantic["diagnostic_schema_version"] = "1"
                    semantic["diagnostic_points"] = points
                    semantic["diagnostic_complete"] = matched_result.diagnostic_complete and len(points) == len(matched_result.diagnostic_points)
            # Level and its override are report facts; the verdict is unchanged.
            if matched_result and matched_result.status == "NG" and status == "NG":
                if matched_result.severity:
                    semantic["severity"] = matched_result.severity
                if matched_result.severity_override is not None:
                    semantic["severity_override"] = matched_result.severity_override.model_dump(mode="json")
            if evidence_incomplete:
                semantic["evidence_incomplete"] = True
            performed = getattr(matched_result, "checks_performed", None) if matched_result is not None else None
            if type(performed) is int and performed >= 0:
                semantic["checks_performed"] = performed
            assertions = getattr(matched_result, "assertions_performed", None)
            if type(assertions) is int and assertions >= 0:
                semantic["assertions_performed"] = assertions
            basis = str(getattr(matched_result, "empty_scope_basis", "") or "").strip() if matched_result is not None else ""
            if basis:
                semantic["empty_scope_basis"] = basis
            scope = _finished_scan_scope(matched_result)
            if scope is not None:
                semantic["scope"] = scope
            if matched_result and matched_result.evidence is not None:
                semantic["diagnostics"] = [item.model_dump(exclude_none=True) for item in matched_result.evidence.diagnostics]
            findings.append(
                DeepFinding(
                    item_key=item_key,
                    classification=str(clause.get("category") or "客户规则"),
                    item=str(clause.get("rule_to_check") or clause_id),
                    priority=str(clause.get("priority") or (matched_result.priority if matched_result else "P1")),
                    status=status,
                    suggestions=suggestions,
                    locator={
                        "kind": "file_version",
                        "file_id": target.file_id,
                        "file_version_id": target.file_version_id,
                        "filename": target.filename,
                        "rule_item_id": clause_id,
                        "semantic": semantic,
                    },
                )
            )
            rule_items.append(
                {
                    **coverage_row,
                    "item_key": item_key,
                    "coverage": "executed" if matched_result is not None and status != "ERR" else "execution_error",
                    "status": status,
                    "verification_scope": "checker_execution",
                    **({"checks_performed": performed} if type(performed) is int and performed >= 0 else {}),
                }
            )
        duplicate_results: list[tuple[str, AuditResultItem]] = []
        extra_results: list[tuple[str, AuditResultItem]] = []
        for clause_id, bucket in grouped.items():
            start = consumed.get(clause_id, 0)
            for result in bucket[start:]:
                if clause_id in expected_counts:
                    duplicate_results.append((clause_id, result))
                else:
                    extra_results.append((clause_id, result))
        for index, result in enumerate(unnamed, start=1):
            status, suggestions, evidence_incomplete, sources = _checker_finding(result, file_version_id=target.file_version_id, file_facts=file_facts, frozen_sha256=frozen_sha256)
            locator_gap = locator_gap or evidence_incomplete or not sources
            findings.append(
                DeepFinding(
                    item_key=unique_item_key(f"{target.file_version_id}:binding:missing-clause-id-{index}"),
                    classification=result.classification or "客户规则",
                    item=result.item or "未命名条款",
                    priority=result.priority or "P1",
                    status=status,
                    suggestions=suggestions,
                    locator={
                        "kind": "file_version",
                        "file_id": target.file_id,
                        "file_version_id": target.file_version_id,
                        "filename": target.filename,
                        "rule_item_id": f"missing-clause-id-{index}",
                        "semantic": {
                            "rule_version_id": target.rule_version_id,
                            "clause_id": f"missing-clause-id-{index}",
                            "rule_text": result.item or "",
                            "sources": sources,
                            "verification_scope": "checker_execution",
                            "evidence_incomplete": True,
                            "binding": "missing_clause_id",
                        },
                    },
                )
            )
        for clause_id, result in extra_results:
            status, suggestions, evidence_incomplete, sources = _checker_finding(result, file_version_id=target.file_version_id, file_facts=file_facts, frozen_sha256=frozen_sha256)
            locator_gap = locator_gap or evidence_incomplete or not sources
            item_key = unique_item_key(f"{target.file_version_id}:rule:{clause_id}")
            findings.append(
                DeepFinding(
                    item_key=item_key,
                    classification=result.classification or "客户规则",
                    item=result.item or clause_id,
                    priority=result.priority or "P1",
                    status=status,
                    suggestions=suggestions,
                    locator={
                        "kind": "file_version",
                        "file_id": target.file_id,
                        "file_version_id": target.file_version_id,
                        "filename": target.filename,
                        "rule_item_id": clause_id,
                        "semantic": {
                            "rule_version_id": target.rule_version_id,
                            "clause_id": clause_id,
                            "rule_text": result.item or "",
                            "sources": sources,
                            "verification_scope": "checker_execution",
                            "evidence_incomplete": True,
                            "binding": "extra",
                        },
                    },
                )
            )
        for clause_id, result in duplicate_results:
            status, suggestions, evidence_incomplete, sources = _checker_finding(result, file_version_id=target.file_version_id, file_facts=file_facts, frozen_sha256=frozen_sha256)
            locator_gap = locator_gap or evidence_incomplete or not sources
            item_key = unique_item_key(f"{target.file_version_id}:rule:{clause_id}")
            findings.append(
                DeepFinding(
                    item_key=item_key,
                    classification=result.classification or "客户规则",
                    item=result.item or clause_id,
                    priority=result.priority or "P1",
                    status=status,
                    suggestions=suggestions,
                    locator={
                        "kind": "file_version",
                        "file_id": target.file_id,
                        "file_version_id": target.file_version_id,
                        "filename": target.filename,
                        "rule_item_id": clause_id,
                        "semantic": {
                            "rule_version_id": target.rule_version_id,
                            "clause_id": clause_id,
                            "rule_text": result.item or "",
                            "sources": sources,
                            "verification_scope": "checker_execution",
                            "evidence_incomplete": True,
                            "binding": "duplicate",
                        },
                    },
                )
            )
        clarifications.extend(_merge_clarifications(parsed_results, target.file_version_id, clarifications, set(file_facts)))
        if target.file_version_id in unavailable_sources:
            unchecked.append(f"{target.filename}（原件不可用，未检查）")
        elif all((target.file_version_id, clause_id) in unsupported for clause_id in expected_ids):
            unchecked.append(f"{target.filename}（未登记检查程序，暂未检查）")
        elif any(item.status != "ERR" and item.clause_id in expected_counts for item in parsed_results):
            checked.append(target.filename)
        else:
            unchecked.append(f"{target.filename}（审核执行失败，未执行）")
    return ExecuteResponse(
        protocol_revision=spec.protocol_revision,
        round_id=spec.round_id,
        files=list(spec.files),
        findings=findings,
        coverage=DeepCoverage(
            checked=checked,
            unchecked=unchecked,
            locator_gap=locator_gap,
            rule_items=rule_items,
            clarifications=clarifications,
        ),
        note="deep_checker_audit",
        usage=dict(usage or {}),
        usage_source=usage_source,
    )


def _pdf_page_locator(locator: str) -> dict | None:
    """Read file:{version};page:N. The version is not replaced by the target file."""
    marker = ";page:"
    if not locator.startswith("file:") or marker not in locator:
        return None
    version, _, rest = locator[len("file:") :].partition(marker)
    if not version or any(character in version for character in " \t;"):
        return None
    page_text, separator, region_text = rest.partition(";region:")
    if not page_text.isascii() or not page_text.isdigit():
        return None
    try:
        page = int(page_text)
    except ValueError:
        return None
    if page < 1:
        return None
    parsed: dict = {"kind": "pdf_page", "page": page}
    if separator:
        try:
            region = json.loads(region_text)
        except json.JSONDecodeError:
            return None
        parsed["region"] = region
    if public_locator(parsed) is None:
        return None
    parsed["file_version_id"] = version
    return parsed


def _gap_blocks_pass(result) -> bool:
    evidence = getattr(result, "evidence", None)
    if evidence is None:
        return False
    for item in evidence.diagnostics:
        if (blocks := getattr(item, "blocks_pass", None)) is not None:
            if blocks:
                return True
            continue
        code = str(getattr(item, "code", "") or "")
        severity = str(getattr(item, "severity", "") or "")
        if severity == "error" or "budget" in code:
            return True
    return False


def _finished_scan_scope(result) -> dict[str, int] | None:
    """Publish only a completed row scan. Assertion counts are not a scan range."""
    raw = getattr(result, "scope", None) if result is not None else None
    if not isinstance(raw, dict) or set(raw) != {"total", "checked", "unknown"}:
        return None
    values = [raw[name] for name in ("total", "checked", "unknown")]
    if any(type(value) is not int or value < 0 for value in values):
        return None
    total, checked, unknown = values
    if checked > total or unknown > total:
        return None
    return {"total": total, "checked": checked, "unknown": unknown}


def unproven_pass(status: object, performed: object, empty_scope_basis: object, suggestions: object, *, assertions: object = None) -> str | None:
    """Why a checker's PASS proves nothing, or None: a PASS that ran no check and names no empty scope is a technical error.

    Sample and candidate runs apply the same rule, so a clause that would fail this way in an audit fails there too."""
    count = assertions if assertions is not None else performed
    if status != "PASS" or str(empty_scope_basis or "").strip() or not (count == 0 or count is None):
        return None
    return "零断言不能判为通过。" if str(suggestions or "").strip() else "空结果不能判为通过。"


def _checker_finding(
    result, *, file_version_id: str, file_facts: Mapping[str, tuple[str, str]], frozen_sha256: Mapping[str, str] | None = None
) -> tuple[Literal["PASS", "NG", "ERR", "UNABLE", "NA"], str, bool, list[dict]]:
    if result is None:
        return "ERR", "本项未执行，不能判为通过。", True, []
    allowed = {"PASS", "NG", "ERR", "UNABLE", "NA"}
    status = result.status if result.status in allowed else "ERR"
    suggestions = result.suggestions or ("本项没有检查结论，不能判为通过。" if status == "ERR" else "")
    performed = getattr(result, "checks_performed", None)
    pending_question = bool(getattr(result, "clarifications", None))
    if pending_question and status == "PASS":
        status = "UNABLE"
        note = "含义未确认，不能判为通过。"
        if note not in suggestions:
            suggestions = f"{suggestions}；{note}" if suggestions else note
    elif pending_question and status == "NA":
        status = "UNABLE"
        note = "含义未确认，不能判为不适用。"
        if note not in suggestions:
            suggestions = f"{suggestions}；{note}" if suggestions else note
    if unproven := unproven_pass(status, performed, getattr(result, "empty_scope_basis", ""), result.suggestions, assertions=getattr(result, "assertions_performed", None)):
        status, suggestions = "ERR", unproven
    elif status == "PASS" and _gap_blocks_pass(result):
        status = "UNABLE"
        note = "原件定位、读取或预算未完成，不能判为通过。"
        if note not in suggestions:
            suggestions = f"{suggestions}；{note}" if suggestions else note
    sources = []
    dropped_source = False
    incomplete = (
        result.evidence is None
        or result.evidence.used == "none"
        or any(item.blocks_pass is True or (item.blocks_pass is None and item.severity in {"error", "warning"}) for item in result.evidence.diagnostics)
    )
    if result.evidence is not None:
        for source in result.evidence.sources:
            item = _public_source(source, fallback_version=file_version_id, file_facts=file_facts, frozen_sha256=frozen_sha256)
            if item is None:
                dropped_source = True
                continue
            sources.append(item)
    if dropped_source:
        incomplete = True
        if status == "PASS":
            status = "UNABLE"
            note = "原件定位不在本次冻结文件中，不能判为通过。"
            if note not in suggestions:
                suggestions = f"{suggestions}；{note}" if suggestions else note
    return cast(Literal["PASS", "NG", "ERR", "UNABLE", "NA"], status), suggestions, incomplete, sources


_OBSERVATION_KEYS = frozenset({"engine", "fact", "image_index", "coverage", "observed_value", "reported_value", "read_region", "observations"})


def _checker_locator(value: dict) -> dict | None:
    """Project only coordinates, never provider metadata, to any customer surface."""
    location = {key: val for key, val in value.items() if key not in _OBSERVATION_KEYS}
    if location.get("kind") == "pdf_region":
        if set(location) != {"kind", "page", "bbox", "coordinate_system"} or location["coordinate_system"] != "pdf_points_unrotated":
            return None
        region = location["bbox"]
        if not isinstance(region, list) or len(region) != 4 or any(type(n) not in {int, float} for n in region) or not (region[0] < region[2] and region[1] < region[3]):
            return None
        return public_locator({"kind": "pdf_page", "page": location["page"], "region": region})
    return public_locator(location)


def _public_source(source, *, fallback_version: str, file_facts: Mapping[str, tuple[str, str]], frozen_sha256: Mapping[str, str] | None = None) -> dict | None:
    """Publish only a typed locator for a file that belongs to this round.

    A JSON locator may name its frozen file (``file_version_id``) and that file's
    digest (``source_sha256``); the rest must be one ``public_locator``.
    """
    locator = source.locator
    if not isinstance(locator, str):
        return None
    source_digest = None
    if locator.startswith("{"):
        try:
            value = json.loads(locator)
        except json.JSONDecodeError:
            return None
        if not isinstance(value, dict):
            return None
        if "source_sha256" in value:
            source_digest = value.pop("source_sha256")
            if not isinstance(source_digest, str) or not source_digest:
                return None
        version = value.pop("file_version_id", "")
        if not isinstance(version, str):
            return None
        parsed = _checker_locator(value)
    else:
        parsed = _pdf_page_locator(locator)
        version = parsed.pop("file_version_id") if parsed is not None else ""
    if parsed is None:
        return None
    version = version.strip() or fallback_version
    facts = file_facts.get(version)
    if facts is None:
        return None
    filename, role = facts
    if source_digest is not None and source_digest != (frozen_sha256 or {}).get(version):
        return None
    if role not in {"target", "reference"} or not str(filename or "").strip():
        return None
    excerpt = getattr(source, "excerpt", "")
    if not isinstance(excerpt, str):
        excerpt = ""
    return {
        "file_version_id": version,
        "filename": filename,
        "role": role,
        "kind": source.kind,
        "locator": parsed,
        "excerpt": excerpt[:500],
    }


def _checked_diagnostic_points(
    points: tuple[DiagnosticPoint, ...],
    *,
    status: Literal["NG", "UNABLE"],
    target_version: str,
    cited: list[dict],
    rule_text: str = "",
    file_facts: Mapping[str, tuple[str, str]],
    frozen_sha256: Mapping[str, str],
) -> list[dict]:
    """Publish independent, located points; the caller retains the full original finding when partial."""
    counts = Counter(point.point_id for point in points)
    published = []
    for point in points:
        if counts[point.point_id] != 1 or status == "UNABLE" and point.kind not in {"blocked_by", "unread", "rule_underspecified"}:
            continue
        if point.kind in {"rule_underspecified", "out_of_range"} and point.rule_quote not in rule_text:
            continue
        checked = []
        for witness in point.sources:
            anchor = _public_source(witness, fallback_version=target_version, file_facts=file_facts, frozen_sha256=frozen_sha256)
            if anchor is None or anchor not in cited:
                break
            if point.kind == "missing_required_field" and anchor["file_version_id"] != target_version:
                break
            checked.append(anchor)
        else:
            # Compare operand slots before deduplication; a unit source cannot replace an operand.
            if point.kind == "mismatch" and not any(checked[0][key] != checked[1][key] for key in ("file_version_id", "locator")):
                continue
            distinct_sources = [source for index, source in enumerate(checked) if source not in checked[:index]]
            published.append({**point.model_dump(mode="json", exclude={"sources"}, exclude_none=True), "sources": distinct_sources})
    return published


def product_result(response: ExecuteResponse, work: RoundWork) -> dict:
    known = {item.file_version_id for item in work.inputs}
    if response.round_id != work.round_id:
        raise DeepError("deep_output_identity_mismatch")
    if [row.file_version_id for row in response.files] != [item.file_version_id for item in work.inputs]:
        raise DeepError("deep_output_identity_mismatch")
    findings: list[dict] = []
    seen: set[str] = set()
    for row in response.findings:
        if row.item_key in seen:
            raise DeepError("deep_output_invalid")
        seen.add(row.item_key)
        locator = row.locator
        version_id = (locator or {}).get("file_version_id")
        if version_id and version_id not in known:
            raise DeepError("deep_output_identity_mismatch")
        findings.append(row.model_dump())
    coverage = DeepCoverage.model_validate(response.coverage.model_dump()).model_dump()
    return {
        "findings": findings,
        "coverage": coverage,
        "note": response.note or "deep_audit",
        "usage": response.usage,
        "usage_source": response.usage_source,
    }
