"""The signed warrant requirements keep independently verified defects and their original locations."""

from pathlib import Path

import fitz
import pytest
from audit.checker_core import ProofChecker
from audit.checker_lib.uaes.resources.warrant import SignatureCrop, StampSearch
from audit.checkers.uaes.U17.checker import clause_1, clause_3, clause_6, clause_7
from audit.contracts import AuditInput, GroupContextInput
from audit.customer_leaves import leaf_rules
from audit.engine.rule_engine import Decision, ReadAbort
from audit.proofs import ClauseProof, ConflictDefect, SupplyDefect, UnreadGap
from documents.original import Original
from openpyxl import Workbook


def checked_proof(result, doc, *peers):
    proof = result.proof
    assert isinstance(proof, ClauseProof)
    text = next(rule["rule_to_check"] for rule in leaf_rules("UAES", "U17")["rules"] if rule["id"] == result.clause_id)
    versions = (doc.file_version_id, *(peer.audit_id for peer in peers))
    checked = ProofChecker.verify_clause_proof(proof, target_version=doc.file_version_id, allowed_versions=versions, rule_text=text)
    assert checked.ok, checked.errors
    assert proof.status == result.status
    return proof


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
    points = checked_proof(result, doc, *files).proof_points()
    (supply,) = (p for p in points if isinstance(p, SupplyDefect))
    assert (supply.mode, supply.part_number, supply.found_part_number) == ("wrong_part", "P-111", "P-999")
    # The unclear plan read first stays open beside the mismatch; read after the mismatch, it is never opened.
    assert ("incomplete.xlsx" in result.suggestions and "另未核实" in result.suggestions) is missing_first
    assert {p.point_id for p in points if isinstance(p, UnreadGap)} == {"plan-header" if missing_first else "plans-unchecked"}
    assert "B2零件号“P-999”" in result.suggestions and "B1零件号" not in result.suggestions
    assert result.evidence
    located = [({**source.locator.model_dump(mode="json"), "file_version_id": source.file_version_id}, source.excerpt) for source in result.evidence.sources]
    mismatch_cites = [(locator["cell"], value) for locator, value in located if locator["file_version_id"] == mismatch.audit_id]
    assert ("B2", "P-999") in mismatch_cites and ("B1", "/") not in mismatch_cites


@pytest.mark.parametrize(("numbers", "title", "expected"), [(("P-111", "P-999"), "Valve body", "UNABLE"), ((), "Wheel housing", "NG"), (("P-111",), "Valve body", "PASS")])
def test_unknown_part_identity_is_not_a_proved_mismatch_but_name_is_independent(tmp_path, numbers, title, expected):
    doc = warrant(tmp_path / "warrant.pdf", "Customer Part Number: P-111", "Part Name: Valve body")
    submission = plan(tmp_path, "plan", *(("零件号", value) for value in numbers), ("零件名称", title))

    result = clause_7(doc, group(doc, submission))

    assert result.status == expected
    points = checked_proof(result, doc, submission).proof_points()
    assert not any(isinstance(p, SupplyDefect) for p in points)
    if expected == "NG":
        assert any(isinstance(p, ConflictDefect) for p in points)
        assert "Wheel housing”不一致" in result.suggestions
    elif expected == "UNABLE":
        assert result.evidence
        assert {"P-111", "P-999"} <= {source.excerpt for source in result.evidence.sources}


@pytest.mark.parametrize(("role", "status"), [("控制计划", "ERR"), ("过程流程图", "NA")])
def test_only_an_unreadable_potential_plan_blocks_non_applicability(tmp_path, role, status):
    doc = warrant(tmp_path / "warrant.pdf", "Customer Part Number: P-111", "Part Name: Valve body")
    assert clause_7(doc, group(doc, unavailable={"peer": role})).status == status


def test_missing_peer_is_na_and_a_proved_mismatch_stops_before_the_broken_plan(tmp_path):
    doc = warrant(tmp_path / "warrant.pdf", "Customer Part Number: P-111", "Part Name: Valve body")
    mismatch = plan(tmp_path, "mismatch", ("零件号", "P-999"), ("零件名称", "Valve body"))
    broken_path = tmp_path / "broken.xlsx"
    broken_path.write_bytes(b"not a spreadsheet")
    broken = AuditInput(audit_id="broken", file_url=str(broken_path))

    assert clause_7(doc, group(doc)).status == "NA"
    result = clause_7(doc, group(doc, mismatch, broken))
    assert result.status == "NG"
    points = checked_proof(result, doc, mismatch, broken).proof_points()
    assert any(isinstance(p, UnreadGap) and p.point_id == "plans-unchecked" for p in points)
    assert "broken.xlsx" not in result.suggestions and "P-999" in result.suggestions
    assert result.evidence and any(source.excerpt == "P-999" for source in result.evidence.sources)


@pytest.mark.parametrize(("decision", "status"), [(Decision.UNABLE, "UNABLE"), (Decision.ERR, "ERR")])
def test_contact_defect_survives_unread_seal_without_hiding_technical_failure(tmp_path, monkeypatch, decision, status):
    doc = warrant(tmp_path / "warrant.pdf")

    def transcribe(image, prompt, schema, subject, **kwargs):
        if schema is SignatureCrop:
            return SignatureCrop(label="Supplier Authorized Signature", entire_field=True, mark="handwriting", detail="签署线确有笔迹")
        if schema is StampSearch:
            raise ReadAbort(decision, "独立印迹读取没有完成")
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
    if expected == "ERR":
        assert result.proof is None
    else:
        proof = checked_proof(result, doc)
    if expected == "NG":
        (supply,) = (p for p in proof.proof_points() if isinstance(p, SupplyDefect))
        assert (supply.mode, supply.document) == ("missing", "顾客工程批准或偏差许可")
        assert any(isinstance(p, UnreadGap) and p.point_id == "dimensional" for p in proof.proof_points())
        assert "未获偏差即提交" in result.suggestions
        assert result.evidence and any(source.excerpt == "否" for source in result.evidence.sources)


def test_a_printed_signature_ends_the_clause_before_the_seal_is_read(tmp_path, monkeypatch):
    doc = warrant(tmp_path / "warrant.pdf")
    subjects: list[str] = []

    def transcribe(image, prompt, schema, subject, **kwargs):
        subjects.append(subject)
        if schema is SignatureCrop:
            return SignatureCrop(label="Supplier Authorized Signature", entire_field=True, mark="printed_text", detail="签署线只有打印体姓名")
        data = {"supplier_authorized_signature": {"present": True, "field_box": [130, 630, 470, 690]}}
        return {key: {**fact, "bbox": [100, 600, 450, 618]} for key, fact in data.items()}

    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", transcribe)

    result = clause_3(doc)

    assert result.status == "NG" and "未见手写签名" in result.suggestions
    assert "印章全页分区定位" not in subjects
    proof = checked_proof(result, doc)
    (gap,) = (p for p in proof.proof_points() if isinstance(p, UnreadGap))
    assert gap.point_id == "seal-unchecked" and "印章尚未核对" in result.suggestions
    assert any("联系信息未能辨识" in note for note in proof.notes)


def test_a_warrant_own_failure_opens_no_plan_and_claims_no_plan_comparison(tmp_path):
    doc = warrant(tmp_path / "warrant.pdf", "Customer Part Number: TBD", "Part Name: Valve body")
    untouched = plan(tmp_path, "p", ("零件号", "P-111"), ("零件名称", "Valve body"))

    result = clause_7(doc, group(doc, untouched))

    assert result.status == "NG"
    points = checked_proof(result, doc, untouched).proof_points()
    assert any(isinstance(p, UnreadGap) and p.point_id == "plans-unchecked" for p in points)
    assert "TBD" in result.suggestions and "表头不一致" not in result.suggestions and "p.xlsx" not in result.suggestions


def test_unseen_contact_field_is_stated_as_unseen_not_missing(tmp_path, monkeypatch):
    doc = warrant(tmp_path / "warrant.pdf")

    def transcribe(image, prompt, schema, subject, **kwargs):
        if schema is SignatureCrop:
            return SignatureCrop(label="Supplier Authorized Signature", entire_field=True, mark="handwriting", detail="签署线确有笔迹")
        if schema is StampSearch:
            raise ReadAbort(Decision.UNABLE, "独立印迹读取没有完成")
        data = {
            "supplier_authorized_signature": {"present": True, "field_box": [130, 630, 470, 690]},
            "print_name": {"present": True, "value": "Alex"},
            "title": {"present": True, "value": "Quality engineer", "role_as_written": "Quality engineer"},
            "phone": {"present": False},
            "email": {"present": True, "value": "alex@example.com"},
            "signed_date": {"present": True, "value": "2026-09-17"},
        }
        return {key: {**fact, "bbox": [100, 600 + i * 20, 450, 618 + i * 20]} for i, (key, fact) in enumerate(data.items())}

    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", transcribe)

    result = clause_3(doc)

    assert "没有“电话号码”栏" in result.suggestions and "缺少" not in result.suggestions


def test_unrecognised_signing_date_is_unclear_not_invalid(tmp_path, monkeypatch):
    doc = warrant(tmp_path / "warrant.pdf")

    def transcribe(image, prompt, schema, subject, **kwargs):
        if schema is SignatureCrop:
            return SignatureCrop(label="Supplier Authorized Signature", entire_field=True, mark="handwriting", detail="签署线确有笔迹")
        if schema is StampSearch:
            raise ReadAbort(Decision.UNABLE, "独立印迹读取没有完成")
        data = {
            "supplier_authorized_signature": {"present": True, "field_box": [130, 630, 470, 690]},
            "print_name": {"present": True, "value": "Alex"},
            "title": {"present": True, "value": "Quality engineer", "role_as_written": "Quality engineer"},
            "phone": {"present": True, "value": "4155550100"},
            "email": {"present": True, "value": "alex@example.com"},
            "signed_date": {"present": True, "value": "12-May-2024"},
        }
        return {key: {**fact, "bbox": [100, 600 + i * 20, 450, 618 + i * 20]} for i, (key, fact) in enumerate(data.items())}

    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", transcribe)

    result = clause_3(doc)

    # The pattern only failed to recognise the date; it does not prove the value is not a date.
    assert "不是日期" not in result.suggestions and "联系信息不完整" not in result.suggestions
    assert "签署日期“12-May-2024”是否为日期" in result.suggestions


@pytest.mark.parametrize(("changes", "waived"), [("N/A", True), ("ECN-2024-01", False)])
def test_first_submission_exemption_is_stated_only_when_used(tmp_path, monkeypatch, changes, waived):
    doc = warrant(tmp_path / "warrant.pdf")

    def transcribe(image, prompt, schema, subject, **kwargs):
        values = {
            "part_name": "Valve body",
            "customer_part_number": "P-111",
            "drawing_number": "D-111",
            "organization_part_number": "S-111",
            "engineering_change_level": "A",
            "engineering_change_level_date": "2026-09-01",
            "additional_engineering_changes": changes,
            "additional_engineering_changes_date": "2026-09-02",
            "weight": "0.25 kg",
            "purchase_order": "PO-1",
            "tooling_number": "T-1",
            "explanation": "生产节拍: 30秒",
        }
        data = {key: {"present": True, "value": value} for key, value in values.items()}
        data["safety_government_regulation"] = {"present": True, "options": [{"label": "是", "checked": True}, {"label": "否", "checked": False}]}
        data["reason_for_submission"] = {"present": True, "options": [{"label": "首次提交", "checked": True}]}
        return {key: {**fact, "bbox": [100, 300 + i * 20, 450, 318 + i * 20]} for i, (key, fact) in enumerate(data.items()) if key in schema["properties"]}

    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", transcribe)

    result = clause_1(doc)

    assert result.status == "PASS", result.suggestions
    assert ("按豁免处理" in result.suggestions) is waived
