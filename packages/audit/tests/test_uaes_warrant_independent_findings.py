"""The signed warrant requirements keep independently verified defects and their original locations."""

import json
from pathlib import Path

import fitz
import pytest
from audit.checkers.uaes.U17.checker import clause_3, clause_6, clause_7
from audit.contracts import AuditInput, GroupContextInput
from audit.engine.rule_engine import Decision, GuardStop
from documents.original import Original
from openpyxl import Workbook


def warrant(path: Path, *lines: str) -> Original:
    with fitz.open() as pdf:
        page = pdf.new_page()
        for i, text in enumerate(("Part Submission Warrant", *lines), 1):
            page.insert_text((30, i * 28), text)
        pdf.save(path)
    return Original("PSW", path)


def plan(tmp_path: Path, name: str, *fields: tuple[str, str]) -> AuditInput:
    path = tmp_path / f"{name}.xlsx"
    book = Workbook()
    for row in (*fields, ("工序名称", "产品特性")):
        book.active.append(row)
    book.save(path)
    book.close()
    return AuditInput(audit_id=name, file_url=str(path))


def group(doc: Original, *plans: AuditInput, unavailable=None) -> GroupContextInput:
    target = AuditInput(audit_id=doc.file_version_id, file_url=str(doc.path))
    return GroupContextInput(by_audit_id={row.audit_id: row for row in (target, *plans)}, by_doc_type={"控制计划": list(plans)}, unavailable_files=unavailable or {})


@pytest.mark.parametrize("missing_first", [False, True])
def test_exact_mismatch_and_its_coordinate_survive_an_unclear_peer(tmp_path, missing_first):
    doc = warrant(tmp_path / "warrant.pdf", "Customer Part Number: P-111", "Part Name: Valve body")
    mismatch = plan(tmp_path, "mismatch", ("零件号", "/"), ("零件号", "P-999"), ("零件名称", "Valve body"))
    incomplete = plan(tmp_path, "incomplete", ("零件名称", "Valve body"))
    files = (incomplete, mismatch) if missing_first else (mismatch, incomplete)

    result = clause_7(doc, group(doc, *files))

    assert result.status == "NG"
    assert any(p.kind in {"missing_document", "wrong_document"} for p in result.diagnostic_points) and (
        next(p.part_number for p in result.diagnostic_points if p.kind in {"missing_document", "wrong_document"}),
        next(p.found_part_number for p in result.diagnostic_points if p.kind in {"missing_document", "wrong_document"}),
    ) == ("P-111", "P-999")
    assert "incomplete.xlsx" in result.suggestions and "另未核实" in result.suggestions
    assert "B2零件号“P-999”" in result.suggestions and "B1零件号" not in result.suggestions
    assert result.evidence
    located = [(json.loads(source.locator), source.excerpt) for source in result.evidence.sources]
    mismatch_cites = [(locator["cell"], value) for locator, value in located if locator["file_version_id"] == mismatch.audit_id]
    assert ("B2", "P-999") in mismatch_cites and ("B1", "/") not in mismatch_cites


@pytest.mark.parametrize(("numbers", "title", "expected"), [(("P-111", "P-999"), "Valve body", "UNABLE"), ((), "Wheel housing", "NG"), (("P-111",), "Valve body", "PASS")])
def test_unknown_part_identity_is_not_a_proved_mismatch_but_name_is_independent(tmp_path, numbers, title, expected):
    doc = warrant(tmp_path / "warrant.pdf", "Customer Part Number: P-111", "Part Name: Valve body")
    submission = plan(tmp_path, "plan", *(("零件号", value) for value in numbers), ("零件名称", title))

    result = clause_7(doc, group(doc, submission))

    assert result.status == expected
    assert not any(p.kind in {"missing_document", "wrong_document"} for p in result.diagnostic_points)
    if expected == "NG":
        assert "Wheel housing”不一致" in result.suggestions
    elif expected == "UNABLE":
        assert result.evidence
        assert {"P-111", "P-999"} <= {source.excerpt for source in result.evidence.sources}


def test_missing_peer_is_na_but_a_technical_error_keeps_verified_mismatch_in_the_reason(tmp_path):
    doc = warrant(tmp_path / "warrant.pdf", "Customer Part Number: P-111", "Part Name: Valve body")
    mismatch = plan(tmp_path, "mismatch", ("零件号", "P-999"), ("零件名称", "Valve body"))
    broken_path = tmp_path / "broken.xlsx"
    broken_path.write_bytes(b"not a spreadsheet")
    broken = AuditInput(audit_id="broken", file_url=str(broken_path))

    assert clause_7(doc, group(doc)).status == "NA"
    result = clause_7(doc, group(doc, mismatch, broken))
    assert result.status == "ERR"
    assert "broken.xlsx" in result.suggestions and "P-999" in result.suggestions
    assert result.evidence and any(source.excerpt == "P-999" for source in result.evidence.sources)


@pytest.mark.parametrize(("decision", "status"), [(Decision.UNABLE, "UNABLE"), (Decision.ERR, "ERR")])
def test_contact_defect_survives_unread_seal_without_hiding_technical_failure(tmp_path, monkeypatch, decision, status):
    doc = warrant(tmp_path / "warrant.pdf")

    def transcribe(image, prompt, schema, subject, **kwargs):
        if subject == "供方签署栏局部":
            return {"label": "Supplier Authorized Signature", "entire_field": True, "mark": "handwriting", "detail": "签署线确有笔迹"}
        if subject == "印章全页分区定位":
            raise GuardStop(decision, "独立印迹读取没有完成")
        data = {
            "supplier_authorized_signature": {"present": True, "field_box": [130, 630, 470, 690]},
            "print_name": {"present": True, "value": "Alex"},
            "title": {"present": True, "value": "Quality engineer", "role_as_written": "Quality engineer"},
            "phone": {"present": True, "value": "4155550100"},
            "email": {"present": True, "value": "bad-address"},
            "signed_date": {"present": True, "value": "2026-09-17"},
        }
        return {key: {**fact, "bbox": [100, 600 + i * 20, 450, 618 + i * 20]} for i, (key, fact) in enumerate(data.items())}

    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", transcribe)

    result = clause_3(doc)

    assert result.status == status
    assert "bad-address" in result.suggestions
    assert ("独立印迹读取没有完成" in result.suggestions) == (decision == Decision.ERR)
    assert result.evidence and any(source.excerpt == "bad-address" for source in result.evidence.sources)


@pytest.mark.parametrize(("answer", "unavailable", "expected"), [("否", {}, "NG"), ("否", {"approval": "顾客工程批准"}, "ERR"), ("是", {}, "UNABLE"), ("待核", {}, "UNABLE")])
def test_verified_negative_needs_approval_even_if_another_result_is_unreadable(tmp_path, monkeypatch, answer, unavailable, expected):
    doc = warrant(tmp_path / "warrant.pdf")

    def transcribe(image, prompt, schema, subject, **kwargs):
        assert "meets_requirements" in schema["properties"]
        data = {
            "results_area": {"present": True},
            "dimensional": {"present": True, "checked": None, "value": None},
            "material": {"present": True, "checked": True, "value": ""},
            "appearance": {"present": True, "checked": True, "value": ""},
            "statistical": {"present": True, "checked": True, "value": ""},
            "meets_requirements": {"present": True, "options": [{"label": label, "checked": label == answer} for label in ("是", "否", "待核")]},
        }
        return {key: {**fact, "bbox": [100, 600 + i * 20, 450, 618 + i * 20]} for i, (key, fact) in enumerate(data.items())}

    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", transcribe)

    result = clause_6(doc, group(doc, unavailable=unavailable))

    assert result.status == expected
    if expected == "NG":
        assert (
            any(p.kind in {"missing_document", "wrong_document"} for p in result.diagnostic_points)
            and next(p.document for p in result.diagnostic_points if p.kind == "missing_document") == "顾客工程批准或偏差许可"
        )
        assert "未获偏差即提交" in result.suggestions
        assert result.evidence and any(source.excerpt == "否" for source in result.evidence.sources)
