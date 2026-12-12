"""Company PDF agents decide from real converter and original-image artifacts."""

import gc

import fitz
import pytest
from audit.contracts import (
    AuditInput,
    RuleInput,
)
from documents.contracts import ConversionArtifact
from documents.ocr.observation import current_ocr_observation
from openpyxl import Workbook


@pytest.mark.parametrize("leaf", ["li/L04", "nio/N08"])
@pytest.mark.parametrize(("weight", "expected"), [(3.1897, "PASS"), (3.189, "NG")], ids=["valid-weight", "invalid-weight"])
def test_pdf_conversion_uses_actual_values_and_releases_temporary_files_before_return(tmp_path, monkeypatch, run_checks, leaf, weight, expected, native_table_pdf):
    source = tmp_path / "suppliers.pdf"
    regions = native_table_pdf(source, [["零件号", "单件重量"], ["PART-001", weight]])
    original_bytes = source.read_bytes()
    converted = tmp_path / "converted.xlsx"
    workbook = Workbook()
    workbook.active.title = "材料产品及分供方清单"
    workbook.active.append(["零件号", "单件重量"])
    workbook.active.append(["PART-001", weight])
    workbook.save(converted)
    workbook.close()
    auxiliary = tmp_path / "converted.html"
    auxiliary.write_text("conversion diagnostic", encoding="utf-8")

    def convert(file_ref, *, enable_cache=True, doc_type=None):
        assert file_ref.location == str(source)
        assert enable_cache is True
        return ConversionArtifact(success=True, xlsx_path=str(converted), cell_regions={0: regions}, temp_files=[str(converted), str(auxiliary)])

    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", convert)
    rules = RuleInput(
        rule_id="confirmed-supplier-rules",
        type="材料、产品及分供方清单",
        rules=[{"id": str(index), "category": "local_excel_check", "rule_to_check": f"规则 {index}"} for index in range(1, 5)],
    )
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        results = run_checks(AuditInput(audit_id="suppliers", file_url=str(source)), rules, leaf=leaf)

        assert len(results) == 4
        assert results[0].status == expected
        if expected == "NG":
            assert "单件重量必须是四位小数格式" in results[0].suggestions
        assert not converted.exists()
        assert not auxiliary.exists()
        assert source.read_bytes() == original_bytes
    finally:
        if gc_was_enabled:
            gc.enable()
        gc.collect()


@pytest.mark.parametrize("leaf", ["li/L17", "nio/N17"])
@pytest.mark.parametrize("stamp_detected", [True, False])
def test_psw_facts_are_read_directly_through_ocr_configuration(tmp_path, monkeypatch, run_checks, leaf, stamp_detected):
    source = tmp_path / "original.pdf"
    with fitz.open() as document:
        page = document.new_page(width=300, height=320)
        page.insert_text((15, 40), "零件提交保证书", fontname="china-s")
        page.insert_text((15, 120), "经授权的供方代表签字", fontname="china-s")
        page.insert_text((240, 120), "日期", fontname="china-s")
        # The signature row contains ink whose meaning the controlled reader leaves unresolved.
        page.draw_polyline([(160, 118), (177, 108), (172, 116), (192, 110)])
        page.draw_rect(fitz.Rect(25, 215, 75, 265))
        document.save(source)
    original_bytes = source.read_bytes()
    calls = []
    monkeypatch.setenv("PPAP_MODEL_VISION_API_KEY", "test-key")
    monkeypatch.setenv("PPAP_MODEL_VISION_BASE_URL", "https://ocr.invalid/v1")
    monkeypatch.setenv("PPAP_MODEL_VISION_MODEL", "configured-ocr")

    def convert(*args, **kwargs):
        return ConversionArtifact(success=False)

    def read(**request):
        assert request["images"] and all(isinstance(image, bytes) and image.startswith(b"\x89PNG\r\n\x1a\n") for image in request["images"])
        if current_ocr_observation() != 2:
            calls.append(request)
        output = {}
        for field, spec in request["response_schema"]["schema"]["properties"].items():
            if field == "psw_stamp_ends_with_company":
                company_schema = spec.get("items", spec)
                assert company_schema["additionalProperties"] is False
                assert {"value", "reason"} <= set(company_schema["required"])
                assert company_schema["properties"]["value"]["type"] == ["boolean", "null"]
                assert company_schema["properties"]["reason"] == {"type": "string", "minLength": 1, "maxLength": 160}
            if "items" not in spec:
                output[field] = {"value": None, "reason": "受控测试未提供公司结尾事实"} if field == "psw_stamp_ends_with_company" else True if field == "psw_stamp_present" and stamp_detected else None
                continue
            company = field == "psw_stamp_ends_with_company"
            value = True if field == "psw_stamp_present" and stamp_detected else None
            output[field] = [
                {
                    "scope": scope,
                    "value": value,
                    "sources": [{"image_index": 0, "bbox": [0.1, 0.1, 0.3, 0.3]}],
                    "covered_image_indices": [0],
                    "coverage": "unreadable" if company else "complete",
                    ("reason" if company else "excerpt"): "受控测试未提供公司结尾事实" if company else "章区域",
                }
                for scope in spec["items"]["properties"]["scope"]["enum"]
            ]
        return output

    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", convert)
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", read)
    monkeypatch.setattr("documents.ai.run_json", lambda *a, **k: pytest.fail("PSW images must not enter text LLM"))
    rules = RuleInput(
        rule_id="confirmed-psw-rules",
        type="零件提交保证书",
        rules=[{"id": str(index), "category": "local_excel_check", "rule_to_check": f"规则 {index}"} for index in range(1, 11)],
    )
    results = run_checks(AuditInput(audit_id="original-psw", file_url=str(source)), rules, leaf=leaf)
    assert len(results) == 10
    assert results[2].status == results[4].status == results[7].status == "UNABLE"
    assert results[4].evidence.used == ("visual" if stamp_detected else "none")
    if stamp_detected:
        assert {(s.file_version_id, s.locator.kind, s.locator.page) for s in results[4].evidence.sources} == {("original-psw", "pdf_page", 1)}
    assert calls
    fact_sets = [set(call["response_schema"]["schema"]["properties"]) for call in calls]
    assert fact_sets[0] == {"psw_stamp_present", "psw_stamp_ends_with_company"}
    assert all("psw_stamp_ending_text" not in fields for fields in fact_sets)
    assert {"authorized_signature_present"} in fact_sets
    assert {"disposition_visible", "approved_checked", "conditional_checked", "rejected_checked"} in fact_sets
    assert len({tuple(sorted(fields)) for fields in fact_sets}) == len(fact_sets)
    assert {"submission_any_checked", "submission_other_present"} in fact_sets
    assert source.read_bytes() == original_bytes


@pytest.mark.parametrize("leaf", ["li/L04", "nio/N08"])
@pytest.mark.parametrize(("weight", "expected"), [(3.1897, "PASS"), (3.189, "NG")])
def test_supplier_alias_executes_the_existing_checker_on_actual_workbook_values(tmp_path, run_checks, leaf, weight, expected):
    path = tmp_path / "suppliers.xlsx"
    workbook = Workbook()
    workbook.active.title = "材料产品及分供方清单"
    workbook.active.append(["零件号", "单件重量"])
    workbook.active.append(["PART-001", weight])
    workbook.save(path)
    workbook.close()
    rules = RuleInput(
        rule_id="confirmed-supplier-rules",
        type="材料分供方",
        rules=[{"id": str(index), "category": "local_excel_check", "rule_to_check": f"规则 {index}"} for index in range(1, 5)],
    )

    results = run_checks(AuditInput(audit_id="supplier-alias", file_url=str(path)), rules, leaf=leaf)

    assert results[0].status == expected
    if expected == "NG":
        assert "单件重量必须是四位小数格式" in results[0].suggestions


@pytest.mark.parametrize("broken", [False, True])
def test_table_view_releases_declared_temps_even_when_loading_fails(tmp_path, monkeypatch, broken):
    from contextlib import nullcontext

    from audit.tools.read import FormInputError, table_view
    from audit.tools.scan_transcription import Manifest
    from documents.original import Original
    from documents.pdf import PdfSpec

    source = tmp_path / "source.pdf"
    converted = tmp_path / "converted.xlsx"
    if broken:
        converted.write_bytes(b"not a workbook")
    else:
        Workbook().save(converted)
    artifact = ConversionArtifact(success=True, xlsx_path=str(converted), temp_files=[str(converted)])
    monkeypatch.setattr("audit.tools.read.readable_pdf", lambda path: (str(path), Manifest()))
    monkeypatch.setattr("audit.tools.read.convert_pdf_to_excel_auto", lambda *args, **kwargs: artifact)
    with pytest.raises(FormInputError) if broken else nullcontext():
        with table_view(Original("target", source), PdfSpec()) as (book, _, _):
            assert book.active is not None
    assert not converted.exists()
