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
        for y, title in ((20, "零件提交保证书"), (45, "提交原因"), (190, "经授权的供方代表签字"), (240, "认可情况")):
            page.insert_text((25, y), title, fontname="china-s")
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

    def observe(images, fields, witness, *, field_scopes, **kwargs):
        calls.append(set(fields))
        assert {"submission_any_checked", "submission_other_present"} <= set(fields)
        values = {"submission_any_checked": checked, "submission_other_present": False, "submission_other_content": False}
        result = {}
        for field, scopes in field_scopes.items():
            for scope in scopes:
                value = values.get(field)
                image = next(img for img in images if img.locator.get("page") == int(scope.split(":")[-1]))
                location = {
                    **image.locator,
                    "kind": "pdf_region",
                    "file_version_id": "frozen-pdf",
                    "scope": scope,
                    "bbox": [25.0, 55.0, 35.0, 65.0],
                    "coordinate_system": "pdf_points_unrotated",
                    "coverage": "complete",
                    "fact": field,
                    "observed_value": value,
                }
                if alteration:
                    location[alteration] = {"file_version_id": "foreign-version", "source_sha256": "0" * 64, "page": 2, "bbox": [-1, 55, 35, 65], "coordinate_system": "image_pixels"}[alteration]
                witness(location, f"{field} = {value}", visual=True)
                result.setdefault(scope, {})[field] = value
        return result

    monkeypatch.setattr("audit.engine.checkers.psw_scope.observe_ocr_scopes", observe)
    leaf = "L17" if company == "li" else "N17"
    suite = next(item for item in predefined_directory_suites() if item.source_path == f"{company}/{leaf}")
    fn_name = suite.entrypoints[f"{leaf}:7"].split(":", 1)[1]
    clause_7 = getattr(importlib.import_module(f"audit.checkers.{company}.{leaf}.checker"), fn_name)
    audit_item = AuditInput(audit_id="frozen-pdf", file_url=str(pdf), file_metadata={"source_sha256": digest})
    batch = GroupContextInput(by_audit_id={"frozen-pdf": audit_item})
    with bind_runtime(None):
        result = clause_7(Original("frozen-pdf", pdf), batch)
    assert len(calls) == 1
    assert result.status == expected
    assert result.proof is not None and result.proof.status == expected
    status, _, _incomplete, sources = _checker_finding(result, file_version_id="frozen-pdf", file_facts={"frozen-pdf": (pdf.name, "target")}, frozen_sha256={"frozen-pdf": digest})
    assert status == expected
    decisive = [src for src in sources if src["locator"].get("region") == [25.0, 55.0, 35.0, 65.0]]
    if expected in {"NG", "PASS"}:
        assert result.checks_performed and result.evidence.used in {"visual", "both"}
        assert decisive and all(src["file_version_id"] == "frozen-pdf" and src["locator"]["page"] == 1 for src in decisive)
        assert set(result.evidence.conversion_strategies) >= {"native_pdf", "ocr_llm"}
    else:
        assert not decisive and all(point.kind.endswith("gap") for point in result.proof.proof_points())
    assert pdf.read_bytes() == original


@pytest.mark.parametrize(("company", "leaf"), [("li", "L17"), ("nio", "N17")])
@pytest.mark.parametrize("extension", ["xlsx", "pdf"])
def test_one_execution_uses_one_audit_day_for_identical_registered_warrants(tmp_path, monkeypatch, company, leaf, extension):
    from datetime import date, timedelta

    from agent.execution import audit_runtime
    from audit.checker_core import ExecutionSnapshot, FrozenInput, FrozenTarget, RuleBinding, checker_digest
    from audit.customer_leaves import leaf_rules
    from audit.engine.checkers import psw_scope, psw_visual_evidence
    from documents.original import digest

    approved = date(2026, 9, 11)
    start_day = approved + timedelta(days=92)
    calls = []

    class Midnight(date):
        @classmethod
        def today(cls):
            day = start_day if not calls else start_day + timedelta(days=1)
            calls.append(day)
            return day

    monkeypatch.setattr(audit_runtime, "date", Midnight)
    monkeypatch.setattr(psw_visual_evidence, "date", Midnight)
    path = tmp_path / f"psw.{extension}"
    if extension == "xlsx":
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "零件提交保证书"
        sheet["A1"] = "零件提交保证书 PSW"
        sheet["A25"], sheet["B25"], sheet["C25"], sheet["D25"] = "认可情况", "☐ 批准", "☒ 条件批准", "☐ 拒绝"
        sheet["P26"], sheet["Q26"] = "日期", approved.isoformat()
        sheet["A37"] = "经授权的供方代表签字"
        workbook.save(path)
        workbook.close()
    else:
        with fitz.open() as document:
            page = document.new_page(width=400, height=500)
            for y, text in ((25, "零件提交保证书"), (65, "经授权的供方代表签字"), (110, "认可情况"), (180, approved.isoformat())):
                page.insert_text((30, y), text, fontname="china-s")
            for x, label in ((120, "□批准"), (200, "√条件批准"), (300, "□拒绝")):
                page.insert_text((x, 110), label, fontname="china-s")
            document.save(path)

        def observe(images, fields, witness, *, field_scopes, **kwargs):
            facts = {}
            for field, scopes in field_scopes.items():
                value = approved.isoformat() if field == "approval_date" else field in {"disposition_visible", "conditional_checked"}
                for scope in scopes:
                    loc = next(i.locator for i in images if i.locator["page"] == int(scope.split(":")[-1]))
                    region = [25, 162, 125, 185] if field == "approval_date" else [25, 95, 180, 145]
                    witness({**loc, "bbox": region, "fact": field, "observed_value": value, "coverage": "complete"}, str(value), visual=True)
                    facts.setdefault(scope, {})[field] = value
            return facts

        monkeypatch.setattr(psw_scope, "observe_ocr_scopes", observe)
    identifier = f"{leaf}:9"
    customer = {"li": "理想", "nio": "蔚来"}[company]
    rule = next(row for row in leaf_rules(customer, leaf)["rules"] if row["id"] == identifier)
    suite = next(s for s in predefined_directory_suites() if s.source_path == f"{company}/{leaf}")
    programs = suite.program_files
    revision = checker_digest(programs)
    binding = RuleBinding("psw", revision, {identifier: suite.entrypoints[identifier]})
    sources = {name: path.read_bytes() for name in ("first", "second")}
    inputs = tuple(FrozenInput(name, digest(path), "target", f"{name}.{extension}") for name in sources)
    targets = tuple(FrozenTarget(name, "revision", "psw", "a" * 64, {"rules": [rule]}, binding) for name in sources)
    snapshot = ExecutionSnapshot("tenant", "owner", inputs, targets, "runtime", "library", {}, round_id="one-execution")
    findings = audit_runtime.run_audit(snapshot, sources, {revision: programs})["findings"]
    assert [(f["file_version_id"], f["status"]) for f in findings] == [("first", "PASS"), ("second", "PASS")]
    assert all(any(start_day.isoformat() in outcome.get("summary", "") and "92天" in outcome.get("summary", "") for outcome in finding["proof"]["outcomes"]) for finding in findings)
    assert calls == [start_day]
