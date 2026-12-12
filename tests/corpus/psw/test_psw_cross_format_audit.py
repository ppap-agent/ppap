from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest
from audit.checker_lib.li.proof_shard_d import psw_key_fields
from audit.contracts import AuditInput, AuditResultItem, GroupContextInput
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell
from corpus_contracts.core_round import bind_suite, leaf_suite
from corpus_contracts.psw_cross_format_regression import (
    DifferenceKind,
    PswAuditSnapshot,
    compare_psw_snapshots,
)
from documents.contracts import FileRef
from documents.conversion import convert_pdf_to_excel_auto
from documents.original import Original
from openpyxl import load_workbook

_REPO_ROOT = Path(__file__).resolve().parents[3]
_PAIR_ROOT = _REPO_ROOT / "assets" / "li" / "samples" / "模拟测试文件V2-01" / "16-零件提交保证书" / "16-零件提交保证书-上海亚大"


def _li_psw_suite():
    """The 理想 PSW leaf with numeric clause aliases, as the comparison keys rules by index."""
    leaf = leaf_suite("li", PpapDocumentType.PSW.get_type_name())
    body = json.loads(leaf.files["rules.json"])
    rules = [{**row, "id": row["id"].rsplit(":", 1)[-1]} for row in body["rules"]]
    return bind_suite(leaf, {**body, "rules": rules}, {row["id"]: row["id"] for row in rules})


def _run(path: Path, audit_id: str) -> list[AuditResultItem]:
    """Execute every declared li/L17 clause of the leaf over one original, in clause order."""
    suite = leaf_suite("li", PpapDocumentType.PSW.get_type_name())
    module = importlib.import_module("audit.checkers.li.L17.checker")
    original = Original(audit_id, path)
    batch = GroupContextInput(by_audit_id={audit_id: AuditInput(audit_id=audit_id, file_url=str(path))})
    items: list[AuditResultItem] = []
    for clause_id, entry in suite.entrypoints.items():
        try:
            items.append(getattr(module, entry.split(":", 1)[1])(original, batch))
        except Exception as exc:  # the Core executor reports any checker exception as one ERR result
            items.append(
                AuditResultItem(clause_id=clause_id, classification="规则审核", item=clause_id, priority="P0", status="ERR", suggestions=f"checker_failure:{type(exc).__name__}", checks_performed=None)
            )
    return items


def _controlled_visual_facts(response_schema, image_count, prompt=""):
    values = {"authorized_signature_present": True, "psw_stamp_present": True, "submission_any_checked": True}
    result = {}
    for field, schema in response_schema["schema"]["properties"].items():
        company = field == "psw_stamp_ends_with_company"
        value = values.get(field)
        if "items" not in schema:
            result[field] = {"value": value, "reason": "受控测试未提供公司结尾事实"} if company else value
            continue
        observations = []
        for scope in schema["items"]["properties"]["scope"]["enum"]:
            indices = [int(line.split(":", 1)[0].split()[1]) for line in prompt.splitlines() if line.startswith("图 ") and f"'scope': '{scope}'" in line] or list(range(image_count))
            observations.append(
                {
                    "scope": scope,
                    "value": value,
                    "sources": [] if company and value is None else [{"image_index": indices[0], "bbox": [0, 0, 1, 1]}],
                    "covered_image_indices": [] if company and value is None else indices,
                    "coverage": "unreadable" if company and value is None else "complete",
                    ("reason" if company else "excerpt"): "受控测试未提供公司结尾事实" if company else "受控视觉事实",
                }
            )
        result[field] = observations
    return result


def _key_fields(path: Path) -> dict[str, str]:
    fields = psw_key_fields(Original("key-fields", path))
    part_number = ""
    raw = load_workbook(path, data_only=True)
    try:
        for worksheet in raw.worksheets:
            for row in worksheet.iter_rows():
                for offset, cell in enumerate(row):
                    label = str(cell.value or "").replace("\n", "")
                    if "理想汽车零件号" not in label:
                        continue
                    for candidate in row[offset + 1 :]:
                        value = str(candidate.value or "").strip()
                        if value:
                            part_number = value
                            break
                    if part_number:
                        break
                if part_number:
                    break
            if part_number:
                break
    finally:
        raw.close()
    return {"part_number": part_number, "supplier": fields.get("supplier", ""), "weight": fields.get("weight", "")}


def test_real_xlsx_pdf_pair_runs_extraction_and_audit_before_comparison(monkeypatch: pytest.MonkeyPatch) -> None:
    xlsx_path = _PAIR_ROOT.with_suffix(".xlsx")
    pdf_path = _PAIR_ROOT.with_suffix(".pdf")
    monkeypatch.setattr(
        "audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **request: _controlled_visual_facts(request["response_schema"], len(request["images"]), request["prompt"])
    )
    artifact = convert_pdf_to_excel_auto(FileRef(location=str(pdf_path)), enable_cache=True)
    xlsx_results = _run(xlsx_path, "paired-xlsx")
    pdf_results = _run(pdf_path, "paired-pdf")

    assert artifact is not None and artifact.success and artifact.xlsx_path
    reference = PswAuditSnapshot(source_format="xlsx", key_fields=_key_fields(xlsx_path), results=tuple(xlsx_results))
    candidate = PswAuditSnapshot(source_format="pdf", key_fields=_key_fields(Path(artifact.xlsx_path)), results=tuple(pdf_results))

    diff = compare_psw_snapshots(
        reference,
        candidate,
        allowed_format_rule_differences=frozenset({8, 9, 10}),
    )

    assert reference.key_fields
    assert all(reference.key_fields.values())
    assert diff.key_field_mismatches == ()
    assert diff.kind == DifferenceKind.CORRECT_FORMAT_DIFFERENCE, (
        diff,
        [(index, result.status, result.suggestions) for index, result in enumerate(xlsx_results, 1)],
        [(index, result.status, result.suggestions) for index, result in enumerate(pdf_results, 1)],
    )
    assert diff.rule_status_mismatches == (8, 9, 10)
    assert all(result.status != "ERR" and result.evidence is not None for result in xlsx_results + pdf_results)
    reason = xlsx_results[6]
    assert reason.status == "PASS" and reason.evidence is not None
    reason_cells = {(source.kind, source.locator.cell) for source in reason.evidence.sources if isinstance(source.locator, ExcelCell) and source.locator.sheet == "PSW"}
    assert {("visual", "B34"), ("structure", "D34")} <= reason_cells
    assert ("structure", "M43") not in reason_cells
    for index in diff.rule_status_mismatches:
        xlsx_result = xlsx_results[index - 1]
        assert xlsx_result.status == "NG" and pdf_results[index - 1].status == "UNABLE"
        assert xlsx_result.evidence is not None and xlsx_result.evidence.prepared_format == "xlsx"
        cells = {(source.kind, source.locator.cell) for source in xlsx_result.evidence.sources if isinstance(source.locator, ExcelCell) and source.locator.sheet == "PSW"}
        assert {("visual", "E75"), ("visual", "I75"), ("visual", "N75"), ("structure", "E76"), ("structure", "I76"), ("structure", "O76")} <= cells


def test_psw_xlsx_product_round_keeps_clause_statuses() -> None:
    from audit.audits import RoundInput, RoundWork
    from corpus_contracts.core_round import run_suite_round
    from corpus_contracts.product_round import (
        MATCH,
        compare_file,
    )

    xlsx_path = _PAIR_ROOT.with_suffix(".xlsx")
    suite = _li_psw_suite()
    body = json.loads(suite.files["rules.json"])
    clause_results = _run(xlsx_path, "psw-xlsx-clauses")
    # Rules 3 and 5 read the seal and signature visually; the direct clause run has no model replay,
    # so only the deterministic rules are compared here. The PDF test covers the visual rules.
    visual = {3, 5}
    expected = {index: str(getattr(result, "status", "") or "").upper() for index, result in enumerate(clause_results, 1) if index not in visual}
    work = RoundWork("psw-xlsx", "corpus", [RoundInput("target", "psw", "psw-version", xlsx_path.name, "ready", rule_version_id="psw-suite", rule_body=body)])
    result = run_suite_round(work, {"psw-version": xlsx_path.read_bytes()}, suites={"psw-version": suite})
    verdicts = compare_file(
        file_name=xlsx_path.name,
        version_id="psw-version",
        expected=expected,
        result=result,
        setup_error=None,
        expected_coverage="executed",
    )
    failures = [item for item in verdicts if item.kind != MATCH]
    assert not failures, failures


def test_psw_pdf_visual_rules_match_the_xlsx_product_round(model_replay) -> None:
    from audit.audits import RoundInput, RoundWork
    from corpus_contracts.core_round import run_suite_round
    from corpus_contracts.product_round import EXECUTION_FAILURE, MATCH, SETUP_FAILURE, compare_file
    from product.settings import get_settings

    settings = get_settings()
    if model_replay is None and not (settings.PPAP_MODEL_VISION_API_KEY.strip() and settings.PPAP_MODEL_VISION_BASE_URL.strip() and settings.PPAP_MODEL_VISION_MODEL.strip()):
        pytest.fail("setup_failure: dedicated OCR configuration is missing; PDF visual audit did not start")
    pdf_path = _PAIR_ROOT.with_suffix(".pdf")
    xlsx_path = _PAIR_ROOT.with_suffix(".xlsx")
    visual_rules = {3, 5, 7, 8, 9, 10}
    suite = _li_psw_suite()
    work = RoundWork("psw-xlsx-oracle", "corpus", [RoundInput("target", "psw", "psw-version", xlsx_path.name, "ready", rule_version_id="psw-suite")])
    oracle = run_suite_round(work, {"psw-version": xlsx_path.read_bytes()}, suites={"psw-version": suite})
    oracle_rows = compare_file(
        file_name=xlsx_path.name,
        version_id="psw-version",
        expected={index: "PASS" for index in visual_rules},
        result=oracle,
        setup_error=None,
        expected_coverage="executed",
    )
    expected = {}
    for item in oracle_rows:
        if item.kind in {SETUP_FAILURE, EXECUTION_FAILURE} or not item.actual:
            pytest.fail(f"xlsx oracle rule {item.rule_index}: {item.kind} {item.detail}")
        expected[item.rule_index] = item.actual
    work = RoundWork("psw-pdf-visual", "corpus", [RoundInput("target", "psw", "psw-version", pdf_path.name, "ready", rule_version_id="psw-suite")])
    result = run_suite_round(work, {"psw-version": pdf_path.read_bytes()}, suites={"psw-version": suite})
    verdicts = compare_file(
        file_name=pdf_path.name,
        version_id="psw-version",
        expected=expected,
        result=result,
        setup_error=None,
        expected_coverage="executed",
    )
    failures = [item for item in verdicts if item.kind != MATCH]
    assert not failures, failures
