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
from typing import Any, Literal, TypedDict

from documents.contracts import ConversionArtifact, FileRef
from documents.diagnostic_actions import project_diagnostic_actions, resolve_diagnostic_dependencies
from documents.excel import load_excel_workbook
from documents.location import place_label
from documents.model_access import model_access_scope
from documents.word.legacy import disable_office_conversion
from openpyxl import Workbook

from audit import standard_suites
from audit.checker_core import FrozenInput, FrozenTarget, RuleBinding, _ProofTextReader, checker_digest, proof_text_reader, validate_results
from audit.clauses import Clause
from audit.contracts import AuditInput, AuditResultItem, GroupContextInput, RuleInput
from audit.engine.rule_engine.context import ReadAbort
from audit.engine.rule_engine.contracts import Decision
from audit.engine.runtime import bind_runtime
from audit.kinds import PpapDocumentType
from audit.presets import customer_presets, preset_document_type
from audit.proofs import ClauseProof, DrawingIdentity, FileFormat, SupplyDefect, UnsupportedCarrier
from audit.standard_suites import StandardSuite
from audit.tools.batch import counterpart_kind_matches
from audit.tools.scan_transcription import Manifest

IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".bmp", ".gif", ".tif", ".tiff", ".webp", ".heic"})
_TYPE_CODE = re.compile(r"(?:T\d{2}a?|E\d{2}A?)")
_TYPE_ALIASES = {
    "零部件设计验证报告": PpapDocumentType.DPVR,
    "测量报告": PpapDocumentType.DIMENSION_MEASUREMENT_REPORT,
}
_DEFERRED = "待正式审核"
_NO_TEXT = "无文字层或图像原件需正式审核取证"
_UNREADABLE = "原件暂不可读，需正式审核核实"
_NEEDS_ENVIRONMENT = "需正式审核完整环境核实"
_FORMAL_ONLY = "此条款不在快速预检范围内，待正式审核核实"
_PDF = "PDF 内容需正式审核取证"
_NATIVE_EXCEL = frozenset({".xls", ".xlsx", ".xlsm"})

# Opt in by customer and formal clause ID. A new clause never inherits precheck
# eligibility from its document type, obligation class or neighboring clauses.
_PRECHECK_CLAUSES = {
    "UAES": frozenset("IR:2 MSL:1 MSL:3 MSA:5 PFMEA:2 CP:1 CP:2 CP:4 CP:5 SSH:1 SSH:2 PHOTO:1".split()),
    "理想": frozenset(
        """L01:1 L01:8
           L02:1 L02:2 L02:3 L02:4 L02:5 L02:6 L02:7
           L03:1 L03:2 L03:3 L03:6
           L07:1 L07:2
           L08:1 L08:2 L08:3 L08:4 L08:5 L08:6
           L10:1 L10:2 L10:3
           L11:1 L11:2 L11:3 L11:4
           L12:1 L12:2 L12:3
           L14:1 L14:2
           L15:1
           L16:1 L16:2 L16:3 L16:4 L16:5 L16:6""".split()
    ),
    "蔚来": frozenset(
        """N01:1 N01:2 N01:3 N01:5
           N02:1 N02:2
           N03:2 N03:3 N03:4 N03:5
           N04:1 N04:2
           N05:1 N05:2 N05:3 N05:4
           N06:1 N06:2 N06:3 N06:4 N06:5 N06:6 N06:7
           N07:1 N07:2 N07:3 N07:6
           N12:1 N12:2 N12:3
           N14:1 N14:2
           N15:1
           N16:1 N16:2 N16:3 N16:4 N16:5 N16:6""".split()
    ),
}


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


class _ZeroModelRuntime:
    def __init__(self, resources: ExitStack) -> None:
        self._resources = resources
        self._books: dict[Path, Workbook] = {}
        self._failures: dict[Path, Exception] = {}

    def load_workbook_auto(self, file_ref: FileRef) -> Workbook:
        path = Path(file_ref.location).resolve()
        if path.suffix.lower() not in _NATIVE_EXCEL:
            raise ReadAbort(Decision.UNABLE, _NEEDS_ENVIRONMENT)
        if path in self._failures:
            raise self._failures[path]
        if path not in self._books:
            try:
                workbook = load_excel_workbook(str(path))
            except MemoryError:
                raise
            except Exception as exc:
                self._failures[path] = exc
                raise
            self._resources.callback(workbook.close)
            self._books[path] = workbook
        return self._books[path]

    def convert_pdf_to_excel(self, file_ref: FileRef, *, enable_cache: bool = True, spec: Any = None, doc_type: object | None = None) -> ConversionArtifact:
        raise ReadAbort(Decision.UNABLE, _PDF)

    def read_ocr_visual_facts(self, *, images: list[bytes], prompt: str, response_schema: dict[str, Any]) -> dict[str, Any]:
        raise ReadAbort(Decision.UNABLE, "快速预检不调用视觉模型，移交正式审核")

    def readable_pdf(self, path: str | Path) -> tuple[str, Manifest]:
        return str(Path(path)), Manifest()


def _target_suites(inputs: Sequence[PrecheckInput]) -> dict[str, StandardSuite]:
    targets = {item.file_version_id: (item.customer, item.entry_key) for item in inputs if item.role == "target" and item.customer and item.entry_key}
    if not targets:
        return {}
    installed = {(suite.customer, suite.source_entry): suite for suite in standard_suites.predefined_directory_suites()}
    return {fid: installed[key] for fid, key in targets.items()}


def _suffix(filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    return suffix if re.fullmatch(r"\.[a-z0-9]+", suffix) else ""


def _deferred_source(suffix: str) -> str:
    if suffix == ".doc":
        return "旧版 DOC 格式需正式审核转换取证"
    if suffix in IMAGE_SUFFIXES:
        return _NO_TEXT
    if suffix == ".pdf":
        return _PDF
    return "" if suffix in _NATIVE_EXCEL else _NEEDS_ENVIRONMENT


def _one_native_drawing(plan: DrawingIdentity, originals: Sequence[FrozenInput], paths: Mapping[str, Path]) -> bool:
    return len(originals) == 2 and any(
        item.role == "reference"
        and item.file_version_id in paths
        and paths[item.file_version_id].suffix.lower() in _NATIVE_EXCEL
        and counterpart_kind_matches(item.document_type, plan.drawings, customer="UAES")
        for item in originals
    )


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
    checks = [_diagnostic_check(finding, available) for finding in verified]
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
) -> tuple[list[dict], list[dict]]:
    path = paths.get(target.file_version_id)
    if path is None:
        return _criteria(target, {}, {row["id"]: _UNREADABLE for row in target.rules["rules"]}), []
    suffix = path.suffix.lower()
    source_gap = _deferred_source(suffix)
    selected = _PRECHECK_CLAUSES.get(suite.customer, frozenset())
    if not selected.intersection(suite.entrypoints) or (source_gap and "PHOTO:1" not in suite.entrypoints):
        return _criteria(target, {}, {row["id"]: source_gap or _FORMAL_ONLY for row in target.rules["rules"]}), []
    module = importlib.import_module(f"audit.checkers.{suite.source_path.replace('/', '.')}.checker")
    entrypoints: dict[str, Clause] = {clause: getattr(module, value.split(":", 1)[1]) for clause, value in suite.entrypoints.items()}
    original = text_reader.original(target.file_version_id)
    plans = {clause: check.criteria_at(group.audit_at, path.suffix) for clause, check in entrypoints.items()}
    results: list[AuditResultItem | dict] = []
    deferred: dict[str, str] = {}
    for row in target.rules["rules"]:
        clause = row["id"]
        check = entrypoints.get(clause)
        if check is None or clause not in selected:
            deferred[clause] = _FORMAL_ONLY
            continue
        plan = plans[clause]
        if clause == "PHOTO:1":
            if not isinstance(plan, FileFormat) or suffix == ".doc":
                deferred[clause] = source_gap or _FORMAL_ONLY
                continue
        elif source_gap or isinstance(plan, UnsupportedCarrier):
            deferred[clause] = source_gap or _NEEDS_ENVIRONMENT
            continue
        if clause == "MSL:3" and not (isinstance(plan, DrawingIdentity) and _one_native_drawing(plan, originals, paths)):
            deferred[clause] = "快速预检仅比对一份 Excel 清单与一份 Excel 图纸，其他情况待正式审核核实"
            continue
        try:
            result = check(original, group, category=row.get("category") or "规则审核", priority=row.get("priority") or "P0")
        except MemoryError:
            raise
        except Exception:
            deferred[clause] = "预检程序执行异常，需正式审核核实"
            continue
        if result.proof is None and result.evidence is not None:
            versions = {target.file_version_id, *(source.file_version_id for source in result.evidence.sources)}
            results.append({**result.model_dump(mode="json"), "evidence_file_version_ids": sorted(versions)})
        else:
            results.append(result)
    if not results:
        return _criteria(target, {}, deferred), []
    checked = validate_results(results, target=target, inputs=originals, text_reader=text_reader, clause_field_criteria=plans)
    findings = [finding for finding in checked["findings"] if finding["clause_id"] not in deferred]
    return _criteria(target, {finding["clause_id"]: finding for finding in findings}, deferred), [item for item in findings if item["status"] == "NG"]


def _digest(source: bytes | Path | None) -> str:
    if source is None:
        return "0" * 64
    if isinstance(source, Path):
        with source.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    return hashlib.sha256(source).hexdigest()


def run_zero_model_precheck(
    inputs: Sequence[PrecheckInput],
    sources: Mapping[str, bytes | Path],
    *,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, TargetFastPrecheck]:
    """Verify opted-in clauses. Paths are validated originals in the worker's private directory."""
    targets = _target_suites(inputs)
    if not targets:
        return {}
    outputs: dict[str, TargetFastPrecheck] = {}
    verified: list[dict] = []
    with ExitStack() as stack, model_access_scope(None), disable_office_conversion():
        directory = None
        paths, by_id, unavailable, rules_by_id = {}, {}, {}, {}
        by_type: dict[str, list[AuditInput]] = defaultdict(list)
        originals = []
        for index, item in enumerate(inputs):
            fid = item.file_version_id
            suite = targets.get(fid)
            kind = suite.document_type if suite else _canonical_type(item.document_type)
            source = sources.get(fid)
            digest = item.sha256 or _digest(source)
            originals.append(FrozenInput(fid, digest, item.role, item.filename, kind))
            if source is None:
                unavailable[fid] = kind
                continue
            if isinstance(source, Path):
                path = source
            else:
                if directory is None:
                    directory = Path(stack.enter_context(TemporaryDirectory(prefix="ppap-fast-precheck-")))
                path = directory / f"source-{index}{_suffix(item.filename)}"
                path.write_bytes(source)
                path.chmod(0o400)
            paths[fid] = path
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
        for completed, target in enumerate(frozen, 1):
            fid = target.file_version_id
            # Workbooks, decoded structures and proof caches live for just one target.
            with ExitStack() as resources, bind_runtime(_ZeroModelRuntime(resources)):
                reader = proof_text_reader(paths, group=group, cache_originals=True)
                criteria, findings = _execute(target, targets[fid], group, originals, paths, reader)
            outputs[fid] = {"criteria": criteria, "warnings": [], "statuses": []}
            verified.extend(findings)
            if progress is not None:
                progress(completed, len(frozen))
        _project(outputs, verified, {item.file_version_id: item for item in inputs}, set(paths))
    return outputs
