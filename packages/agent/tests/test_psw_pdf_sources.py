"""PSW original-page results survive strict product evidence projection.

Conversion, object identity and observation receipts are controlled; actual
PDF bytes, shared PSW policy, source validation and product projection are real.
"""

import hashlib
import importlib

import fitz
import pytest
from agent.mapping import _checker_finding
from audit.contracts import AuditInput, GroupContextInput
from audit.engine.checkers.psw_visual_evidence import PSW_RULE_FIELDS, evaluate_psw_observation
from audit.engine.runtime import bind_runtime
from audit.standard_suites import predefined_directory_suites
from documents.contracts import ConversionArtifact
from documents.original import Original
from openpyxl import Workbook


@pytest.mark.parametrize("company", ["li", "nio"])
@pytest.mark.parametrize("checked", [True, False])
@pytest.mark.parametrize(
    ("alteration", "expected"),
    [(None, "PASS"), ("file_version_id", "UNABLE"), ("source_sha256", "UNABLE"), ("page", "UNABLE"), ("bbox", "UNABLE"), ("coordinate_system", "UNABLE")],
)
def test_submission_visual_fallback_keeps_only_verified_original_locations(tmp_path, monkeypatch, company, checked, alteration, expected):
    if not alteration and not checked:
        expected = "NG"
    pdf = tmp_path / "original.pdf"
    with fitz.open() as document:
        page = document.new_page(width=240, height=320)
        page.insert_text((25, 45), "提交原因", fontname="china-s")
        page.draw_rect(fitz.Rect(25, 55, 35, 65), fill=(0, 0, 1))
        document.save(pdf)
    original = pdf.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    prepared = tmp_path / "converted.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "PSW主表"
    sheet["A1"] = "零件提交保证书"
    sheet["A20"] = "提交原因"
    sheet["A45"] = "认可情况"
    workbook.save(prepared)
    workbook.close()

    def convert(file_ref, **kwargs):
        assert file_ref.location == str(pdf)
        return ConversionArtifact(success=True, xlsx_path=str(prepared))

    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", convert)
    calls = []

    def read(audit, fields, witness, *, operation, **kwargs):
        assert audit.audit_id == "frozen-pdf" and audit.file_url == str(pdf)
        assert operation == "psw_rule_7"
        calls.append(operation)
        locator = {
            "kind": "pdf_region",
            "page": 1,
            "bbox": [25.0, 55.0, 35.0, 65.0],
            "coordinate_system": "pdf_points_unrotated",
            "source_sha256": digest,
            "file_version_id": audit.audit_id,
            "scope": "pdf:1",
            "engine": "ocr_llm",
            "fact": "submission_any_checked",
            "coverage": "complete",
        }
        if alteration:
            locator[alteration] = {"file_version_id": "foreign-version", "source_sha256": "0" * 64, "page": 2, "bbox": [-1, 55, 35, 65], "coordinate_system": "image_pixels"}[alteration]
        witness(locator, f"Submission option checked: {checked}.", visual=True)
        return {"submission_any_checked": checked, "submission_other_present": False}

    def observe(audit, rule_no, witness, _cache):
        # This unit controls established facts at the current object-reader
        # boundary. The real policy and downstream provenance checks still run.
        assert rule_no == 7
        facts = read(audit, PSW_RULE_FIELDS[rule_no], witness, operation=f"psw_rule_{rule_no}")
        return evaluate_psw_observation(rule_no, facts)

    monkeypatch.setattr("audit.engine.checkers.psw_scope.evaluate_psw_pdf_rule", observe)
    leaf = "L17" if company == "li" else "N17"
    suite = next(item for item in predefined_directory_suites() if item.source_path == f"{company}/{leaf}")
    fn_name = suite.entrypoints[f"{leaf}:7"].split(":", 1)[1]
    clause_7 = getattr(importlib.import_module(f"audit.checkers.{company}.{leaf}.checker"), fn_name)
    audit_item = AuditInput(audit_id="frozen-pdf", file_url=str(pdf), file_metadata={"source_sha256": digest})
    batch = GroupContextInput(by_audit_id={"frozen-pdf": audit_item})
    with bind_runtime(None):
        result = clause_7(Original("frozen-pdf", pdf), batch)
    assert calls == ["psw_rule_7"]  # The incomplete converted table used the original.
    assert result.status == expected
    assert result.checks_performed == (1 if expected in {"PASS", "NG"} else None)
    assert result.evidence.used == ("visual" if expected in {"PASS", "NG"} else "none")
    assert result.evidence.conversion_strategies == ("native_pdf", "ocr_llm")
    assert len(result.evidence.sources) == (expected in {"PASS", "NG"})
    status, _, incomplete, sources = _checker_finding(
        result,
        file_version_id="frozen-pdf",
        file_facts={"frozen-pdf": (pdf.name, "target")},
        frozen_sha256={"frozen-pdf": digest},
    )
    assert status == expected
    if expected in {"PASS", "NG"}:
        assert incomplete is False
        observed = result.evidence.sources[0]
        assert observed.file_version_id == "frozen-pdf"
        assert observed.locator.model_dump(mode="json") == {"kind": "pdf_page", "page": 1, "region": [25.0, 55.0, 35.0, 65.0]}
        assert sources[0]["file_version_id"] == "frozen-pdf"
        assert sources[0]["locator"] == {"kind": "pdf_page", "page": 1, "region": [25.0, 55.0, 35.0, 65.0]}
    else:
        assert incomplete is True and sources == []
        assert any(note.blocks_pass is True for note in result.evidence.diagnostics)
    assert pdf.read_bytes() == original
