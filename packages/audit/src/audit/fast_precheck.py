"""Run installed customer clauses against selected originals without model grants."""

from __future__ import annotations

import hashlib
import importlib
import json
import re
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Any, Literal, TypedDict, TypeVar

import pymupdf
from documents.contracts import ConversionArtifact, FileRef
from documents.conversion import convert_pdf_to_excel_auto
from documents.diagnostic_actions import project_diagnostic_actions, resolve_diagnostic_dependencies
from documents.excel import load_excel_workbook
from documents.location import place_label
from documents.model_access import model_access_scope
from openpyxl import Workbook

from audit import standard_suites
from audit.checker_core import FrozenInput, FrozenTarget, RuleBinding, _ProofTextReader, checker_digest, proof_text_reader, validate_results
from audit.clauses import Clause
from audit.contracts import AuditInput, AuditResultItem, GroupContextInput, RuleInput
from audit.customer_leaves import LEAVES
from audit.engine.rule_engine.context import ReadAbort
from audit.engine.rule_engine.contracts import Decision
from audit.engine.runtime import bind_runtime
from audit.kinds import PpapDocumentType
from audit.presets import customer_presets, preset_document_type
from audit.proofs import ClauseProof, FileFormat, SupplyDefect
from audit.standard_suites import StandardSuite
from audit.tools.scan_transcription import Manifest

IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".bmp", ".gif", ".tif", ".tiff", ".webp", ".heic"})
_ACTIVE_COUNTS = {"UAES": 19, "理想": 17, "蔚来": 5}
_TYPE_CODE = re.compile(r"(?:T\d{2}a?|E\d{2}A?)")
_TYPE_ALIASES = {
    "零部件设计验证报告": PpapDocumentType.DPVR,
    "测量报告": PpapDocumentType.DIMENSION_MEASUREMENT_REPORT,
}
_DEFERRED = "待正式审核"
_NO_TEXT = "无文字层或图像原件需正式审核取证"
_LONG_PDF = "扫描件或长版 PDF 将在正式审核中完整取证"
_UNREADABLE = "原件暂不可读，需正式审核核实"
_NEEDS_ENVIRONMENT = "需正式审核完整环境核实"
_MAX_PDF_PAGES = 40


@cache
def _type_names() -> tuple[dict[str, str], dict[tuple[str, str], str]]:
    names, codes = {}, {}
    for preset in customer_presets():
        name = preset_document_type(preset)
        names[preset.source_type] = name
        codes[preset.customer, name] = preset.source_type
    return names, codes


def _canonical_type(document_type: str | None) -> str | None:
    value = (document_type or "").strip()
    if not value:
        return None
    if _TYPE_CODE.fullmatch(value):
        return _type_names()[0].get(value, value)
    kind = _TYPE_ALIASES.get(value) or PpapDocumentType.from_string(value)
    return value if kind == PpapDocumentType.UNKNOWN else kind.get_type_name()


def precheck_type_code(document_type: str | None, customer: str | None) -> str | None:
    value = (document_type or "").strip()
    if _TYPE_CODE.fullmatch(value):
        return value
    names, codes = _type_names()
    kind = _canonical_type(value)
    if kind is None:
        return None
    own = codes.get((customer, kind)) if customer is not None else None
    return own or next((code for code, name in names.items() if len(code) == 3 and name == kind), None)


def resolve_precheck_entry(customer: str | None, document_type: str | None, rule_body: Mapping[str, Any] | None = None) -> str | None:
    if customer is None or customer not in _ACTIVE_COUNTS:
        return None
    leaves = LEAVES[customer][: _ACTIVE_COUNTS[customer]]
    if isinstance(rule_body, Mapping) and rule_body.get("customers") == [customer]:
        preset = rule_body.get("preset_key")
        for leaf in leaves:
            if leaf.entry == preset:
                return leaf.entry
    code = precheck_type_code(document_type, customer)
    return next((leaf.entry for leaf in leaves if leaf.source_type == code), None)


@dataclass(frozen=True)
class PrecheckInput:
    file_version_id: str
    filename: str
    sha256: str
    role: Literal["target", "reference"]
    document_type: str | None
    entry_key: str | None
    customer: str | None
    project_id: str | None = None
    model: str | None = None
    part: str | None = None
    recognized_customer: str | None = None


class TargetFastPrecheck(TypedDict):
    criteria: list[dict]
    warnings: list[dict]
    statuses: list[dict]


_T = TypeVar("_T")


class _ZeroModelRuntime:
    def __init__(self, resources: ExitStack) -> None:
        self._resources = resources
        self._cache: dict[tuple, Any] = {}
        self._failures: dict[tuple, Exception] = {}

    def _once(self, key: tuple, load: Callable[[], _T]) -> _T:
        if key in self._failures:
            raise self._failures[key]
        if key not in self._cache:
            try:
                self._cache[key] = load()
            except Exception as exc:
                self._failures[key] = exc
                raise
        return self._cache[key]

    def pdf_gap(self, path: Path) -> str:
        def inspect() -> str:
            try:
                with pymupdf.open(path) as pdf:
                    if pdf.needs_pass or not pdf.page_count:
                        return _UNREADABLE
                    if pdf.page_count > _MAX_PDF_PAGES:
                        return _LONG_PDF
                    return "" if any(page.get_text().strip() for page in pdf) else _NO_TEXT
            except (OSError, RuntimeError, ValueError):
                return _UNREADABLE

        return self._once(("pdf", path), inspect)

    def load_workbook_auto(self, file_ref: FileRef) -> Workbook:
        path = Path(file_ref.location).resolve()
        if path.suffix.lower() == ".pdf":
            raise ReadAbort(Decision.UNABLE, "PDF 必须提供本次文件的 PdfSpec")

        def load() -> Workbook:
            workbook = load_excel_workbook(str(path))
            self._resources.callback(workbook.close)
            return workbook

        return self._once(("excel", path), load)

    def convert_pdf_to_excel(self, file_ref: FileRef, *, enable_cache: bool = True, spec: Any = None, doc_type: object | None = None) -> ConversionArtifact:
        path = Path(file_ref.location).resolve()
        if self.pdf_gap(path):
            raise ReadAbort(Decision.UNABLE, _LONG_PDF)
        spec_key = spec.model_dump_json() if hasattr(spec, "model_dump_json") else repr(spec)

        def convert() -> ConversionArtifact:
            artifact = convert_pdf_to_excel_auto(file_ref, enable_cache=enable_cache, spec=spec, doc_type=doc_type)
            self._resources.callback(artifact.close)
            return artifact.model_copy(update={"temp_files": []})

        return self._once(("conversion", path, spec_key, str(doc_type)), convert)

    def read_ocr_visual_facts(self, *, images: list[bytes], prompt: str, response_schema: dict[str, Any]) -> dict[str, Any]:
        raise ReadAbort(Decision.UNABLE, "快速预检不调用视觉模型，移交正式审核")

    def readable_pdf(self, path: str | Path) -> tuple[str, Manifest]:
        return str(Path(path)), Manifest()


def _target_suites(inputs: Sequence[PrecheckInput]) -> dict[str, StandardSuite]:
    active = {(customer, leaf.entry) for customer, count in _ACTIVE_COUNTS.items() for leaf in LEAVES[customer][:count]}
    targets = [item for item in inputs if item.role == "target" and (item.customer, item.entry_key) in active]
    if not targets:
        return {}
    installed = {(suite.customer, suite.source_entry): suite for suite in standard_suites.predefined_directory_suites()}
    return {item.file_version_id: installed[item.customer, item.entry_key] for item in targets if item.customer is not None and item.entry_key is not None}


def _suffix(filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    return suffix if re.fullmatch(r"\.[a-z0-9]+", suffix) else ""


def _deferred_source(path: Path, runtime: _ZeroModelRuntime) -> str:
    if path.suffix == ".doc":
        return "旧版 DOC 格式需正式审核转换取证"
    if path.suffix in IMAGE_SUFFIXES:
        return _NO_TEXT
    return runtime.pdf_gap(path) if path.suffix == ".pdf" else ""


def _reason(finding: dict) -> str:
    if finding["status"] == "ERR":
        return _NEEDS_ENVIRONMENT
    reason = finding.get("suggestions") or ""
    for code, message in (
        ("model_unavailable", "需正式审核调用模型核实原件事实"),
        ("checker_reference_unavailable", "关联原件暂不可读，需正式审核核实"),
        ("execution_failed", _NEEDS_ENVIRONMENT),
        ("checker_failure", _NEEDS_ENVIRONMENT),
    ):
        if code in reason:
            return message
    return reason if re.search(r"[\u4e00-\u9fff]", reason) else "需正式审核进一步取证"


def _criteria(target: FrozenTarget, findings: dict[str, dict], deferred: Mapping[str, str]) -> list[dict]:
    criteria = []
    for row in target.rules["rules"]:
        clause = row["id"]
        finding = findings.get(clause)
        item = {"criterion_id": clause, "criterion": row.get("category") or clause, "source": target.suite_key, "location": "", "evidence": "", "code": None}
        if clause in deferred or finding is None:
            item.update(result=_DEFERRED, reason=deferred.get(clause, "该条款需在正式审核中核实"), unread=True)
        elif finding["status"] in {"UNABLE", "ERR"}:
            item.update(result=_DEFERRED, reason=_reason(finding), unread=True)
        else:
            status = finding["status"]
            item.update(result={"PASS": "满足", "NA": "不适用", "NG": "不满足"}[status], reason=finding["suggestions"], unread=False)
            if status in {"PASS", "NG"}:
                source: dict = next(iter((finding.get("evidence") or {}).get("sources") or ()), {})
                item.update(location=place_label(source.get("locator")) or "", evidence=source.get("excerpt") or "")
            if status == "NG":
                item["code"] = clause
        criteria.append(item)
    return criteria


def _diagnostic_check(finding: dict, available: set[str]) -> dict:
    proof = ClauseProof.model_validate(finding["proof"])
    points = [point.model_dump(mode="json") for point in proof.proof_points()]
    target_id, clause = finding["file_version_id"], finding["clause_id"]
    check = {
        "rule_item": {"id": clause},
        "finding": {
            "status": finding["status"],
            "suggestions": finding["suggestions"],
            "locator": {"file_version_id": target_id, "semantic": {"diagnostic_schema_version": "2", "proof_points": points}},
        },
        "evidence": (finding.get("evidence") or {}).get("sources") or [],
    }
    check["diagnostic_actions"] = project_diagnostic_actions(check, visible_file_ids=available, target_file_version_id=target_id)
    return check


def _source_mismatches(check: dict, target: PrecheckInput, inputs: Mapping[str, PrecheckInput]) -> tuple[list[dict], dict[str, str]]:
    statuses = []
    mismatch_peer_by_point_id: dict[str, str] = {}
    for point in check["finding"]["locator"]["semantic"]["proof_points"]:
        if point["kind"] != "supply_defect" or point["mode"] != "wrong_part":
            continue
        defect = SupplyDefect.model_validate(point)
        doc, expected, found = defect.document, defect.part_number, defect.found_part_number
        for source in defect.sources:
            peer = inputs.get(source.file_version_id)
            if peer is None or peer.file_version_id == target.file_version_id or not defect.identifies_part(source.excerpt):
                continue
            mismatch_peer_by_point_id.setdefault(point["point_id"], peer.file_version_id)
            statuses.append(
                {
                    "code": "S07",
                    "scope": "content",
                    "file_version_id": target.file_version_id,
                    "filename": target.filename,
                    "note": f"比对源《{doc}》零件号 {found} 与被审文件零件号 {expected} 不一致，该项无法比对。",
                    "source_mismatch": {
                        "document": doc,
                        "document_type": precheck_type_code(peer.document_type, target.customer) or peer.document_type or doc,
                        "identity": "零件号",
                        "value": expected,
                        "found_value": found,
                        "found_file_version_id": peer.file_version_id,
                        "found_filename": peer.filename,
                    },
                }
            )
    return statuses, mismatch_peer_by_point_id


def _warning(target: PrecheckInput, item: dict, action: dict, inputs: Mapping[str, PrecheckInput], *, mismatch_peer: str | None = None) -> dict:
    location, excerpt = item["location"], item["evidence"]
    if source := next(iter(action.get("sources") or ()), None):
        location, excerpt = place_label(source.get("locator")), source.get("excerpt")
        peer = inputs.get(str(source.get("file_version_id") or ""))
        if location and peer is not None and peer != target:
            location = f"{peer.filename} › {location}"
    warning = {
        "code": item["criterion_id"],
        "title": item["criterion"],
        "level": "warn",
        "file_version_id": target.file_version_id,
        "filename": target.filename,
        "location": location or target.filename,
        "evidence": excerpt or "—",
        "problem": action["problem"],
        "action": action["fix"],
        "responsibility": "提交方",
        "scope": "content",
        "obligation_key": action.get("obligation_key"),
    }
    if action.get("action_kind") in {"complete_field", "verify", "supply"}:
        warning["action_kind"] = action["action_kind"]
    if mismatch_peer:
        warning["mismatch_file_version_id"] = mismatch_peer
    return warning


def _project(outputs: dict[str, TargetFastPrecheck], verified: list[dict], inputs: Mapping[str, PrecheckInput], available: set[str]) -> None:
    checks = [_diagnostic_check(finding, available) for finding in verified if finding["status"] == "NG"]
    resolve_diagnostic_dependencies(checks)
    criteria = {(fid, row["criterion_id"]): row for fid, result in outputs.items() for row in result["criteria"]}
    warnings_seen: set[tuple] = set()
    mismatches_seen: set[tuple] = set()
    for check in checks:
        fid = check["finding"]["locator"]["file_version_id"]
        clause = check["rule_item"]["id"]
        target, item = inputs[fid], criteria[fid, clause]
        # These are the supplier action kinds in the formal schema 2 projection.
        actions = [action for action in check["diagnostic_actions"] if action["action_kind"] in {"complete_field", "verify", "supply"}]
        points = check["finding"]["locator"]["semantic"]["proof_points"]
        statuses, mismatch_peer_by_point_id = _source_mismatches(check, target, inputs)
        if not actions and not any(point["kind"] == "blocked_gap" for point in points):
            actions = [{"problem": item["reason"], "fix": "对照客户规则核实并修正该条款要求的内容。"}]
        for action in actions:
            key = tuple(action.get("obligation_key") or [fid, clause, action.get("point_id")])
            if key not in warnings_seen:
                warnings_seen.add(key)
                outputs[fid]["warnings"].append(_warning(target, item, action, inputs, mismatch_peer=mismatch_peer_by_point_id.get(action.get("point_id", ""))))
        for status in statuses:
            mismatch = status["source_mismatch"]
            key = (fid, mismatch["found_file_version_id"], mismatch["value"], mismatch["found_value"])
            if key not in mismatches_seen:
                mismatches_seen.add(key)
                outputs[fid]["statuses"].append(status)


def _execute(
    target: FrozenTarget,
    suite: StandardSuite,
    group: GroupContextInput,
    originals: Sequence[FrozenInput],
    paths: Mapping[str, Path],
    text_reader: _ProofTextReader,
    source_gap: str,
) -> tuple[list[dict], list[dict]]:
    path = paths.get(target.file_version_id)
    if path is None:
        return _criteria(target, {}, {row["id"]: _UNREADABLE for row in target.rules["rules"]}), []
    module = importlib.import_module(f"audit.checkers.{suite.source_path.replace('/', '.')}.checker")
    entrypoints: dict[str, Clause] = {clause: getattr(module, value.split(":", 1)[1]) for clause, value in suite.entrypoints.items()}
    original = text_reader.original(target.file_version_id)
    plans = {clause: check.criteria_at(group.audit_at, path.suffix) for clause, check in entrypoints.items()}
    results: list[AuditResultItem | dict] = []
    deferred: dict[str, str] = {}
    deadline = monotonic() + 15
    for row in target.rules["rules"]:
        clause = row["id"]
        check = entrypoints.get(clause)
        if check is None:
            continue
        if source_gap and (path.suffix == ".doc" or not isinstance(plans[clause], FileFormat)):
            deferred[clause] = source_gap
            continue
        if path.suffix == ".pdf" and monotonic() >= deadline:
            deferred[clause] = "原生 PDF 预检时间已用完，需正式审核核实"
            continue
        try:
            result = check(original, group, category=row.get("category") or "规则审核", priority=row.get("priority") or "P0")
        except Exception as exc:
            result = AuditResultItem(
                clause_id=clause,
                classification=row.get("category") or "规则审核",
                item=clause,
                priority=row.get("priority") or "P0",
                status="ERR",
                suggestions=f"checker_failure:{type(exc).__name__}",
            )
        if result.proof is None and result.evidence is not None:
            versions = {target.file_version_id, *(source.file_version_id for source in result.evidence.sources)}
            results.append({**result.model_dump(mode="json"), "evidence_file_version_ids": sorted(versions)})
        else:
            results.append(result)
    checked = validate_results(results, target=target, inputs=originals, text_reader=text_reader, clause_field_criteria=plans)
    findings = [finding for finding in checked["findings"] if finding["clause_id"] not in deferred]
    return _criteria(target, {finding["clause_id"]: finding for finding in findings}, deferred), findings


def run_zero_model_precheck(inputs: Sequence[PrecheckInput], sources: Mapping[str, bytes]) -> dict[str, TargetFastPrecheck]:
    """Run and verify each matched target against the same batch of authorized originals."""
    targets = _target_suites(inputs)
    if not targets:
        return {}
    outputs: dict[str, TargetFastPrecheck] = {}
    verified: list[dict] = []
    with TemporaryDirectory(prefix="ppap-fast-precheck-") as directory, ExitStack() as resources, model_access_scope(None):
        paths, source_gaps, by_id, unavailable, rules_by_id = {}, {}, {}, {}, {}
        by_type: dict[str, list[AuditInput]] = defaultdict(list)
        originals = []
        runtime = _ZeroModelRuntime(resources)
        with bind_runtime(runtime):
            for index, item in enumerate(inputs):
                fid = item.file_version_id
                suite = targets.get(fid)
                kind = suite.document_type if suite else _canonical_type(item.document_type)
                body = sources.get(fid)
                digest = item.sha256 or (hashlib.sha256(body).hexdigest() if body is not None else "0" * 64)
                originals.append(FrozenInput(fid, digest, item.role, item.filename, kind))
                if body is None:
                    unavailable[fid] = kind
                    continue
                path = Path(directory) / f"source-{index}{_suffix(item.filename)}"
                path.write_bytes(body)
                path.chmod(0o400)
                paths[fid] = path
                source_gaps[fid] = _deferred_source(path, runtime)
                if path.suffix == ".doc" or path.suffix == ".pdf" and source_gaps[fid]:
                    unavailable[fid] = kind
                    continue
                audit = AuditInput(
                    audit_id=fid,
                    file_url=str(path),
                    customer=item.recognized_customer,
                    project_id=item.project_id or "default",
                    model=item.model,
                    part=item.part,
                    file_metadata={"original_filename": item.filename, "file_version_id": fid, "sha256": digest, "role": item.role},
                )
                by_id[fid] = audit
                if kind:
                    by_type[kind].append(audit)
            frozen = []
            for fid, suite in targets.items():
                rules, appendix = json.loads(suite.files["rules.json"]), json.loads(suite.files.get("appendix.json", b"[]"))
                binding = RuleBinding(suite.suite_key, checker_digest(suite.program_files), suite.entrypoints)
                frozen.append(FrozenTarget(fid, suite.revision_digest, suite.suite_key, suite.revision_digest, rules, binding, tuple(appendix)))
                rules_by_id[fid] = RuleInput.of(rules, rule_id=suite.revision_digest, appendix=appendix)
            group = GroupContextInput(by_audit_id=by_id, by_doc_type=by_type, rules_by_id=rules_by_id, unavailable_files=unavailable)
            reader = proof_text_reader(paths, group=group, cache_originals=True)
            for target in frozen:
                fid = target.file_version_id
                criteria, findings = _execute(target, targets[fid], group, originals, paths, reader, source_gaps.get(fid, ""))
                outputs[fid] = {"criteria": criteria, "warnings": [], "statuses": []}
                verified.extend(findings)
            _project(outputs, verified, {item.file_version_id: item for item in inputs}, set(paths))
    return outputs
