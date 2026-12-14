"""Confirm unread visual predicates against frozen original locations."""

import fitz
import pytest
from audit.checker_core import ProofChecker, proof_text_reader, verify_fact_answer_proof
from audit.checkers.li.L01.checker import clause_2 as importance
from audit.checkers.li.L03.checker import clause_4 as report_seal
from audit.checkers.li.L10.checker import clause_4 as tooling_picture
from audit.checkers.li.L10.checker import clause_5 as tooling_signatures
from audit.checkers.li.L17.checker import clause_3 as warrant_company
from audit.checkers.li.L17.checker import clause_5 as li_warrant_signatures
from audit.checkers.li.L17.checker import clause_7 as submission_reason
from audit.checkers.nio.N17.checker import signature_and_seal_present as nio_warrant_signatures
from audit.checkers.uaes.U02.checker import clause_1 as signed_form
from audit.checkers.uaes.U09.checker import required_content_and_marks as packaging
from audit.contracts import AuditInput, GroupContextInput
from audit.engine.checkers.psw_visual_evidence import prove_psw_observation
from audit.models import EvidenceSource, ExcelCell, ExcelRange, FileSpan, PdfPage
from audit.presets import preset_clause_text
from audit.proofs import AllOf, AnyOf, BooleanFactEvaluation, ScopeDefect, Undetermined
from audit.tools.audit_ir import Read, Unread
from audit.tools.carrier_proofs import PictureArea, SignatureBox
from audit.tools.visual import boolean_visual_proof
from documents.conversion.pipeline import ConversionArtifact
from documents.original import Original
from openpyxl import Workbook

VERSION = "original"


def verified(clause, path):
    doc = Original(VERSION, path)
    batch = GroupContextInput(by_audit_id={VERSION: AuditInput(audit_id=VERSION, file_url=str(path))})
    result = clause(doc, batch)
    assert result.status == "UNABLE", result.suggestions
    proof = result.proof
    assert proof is not None and proof.status == "UNABLE"
    assert isinstance(proof.fact_evaluation, (BooleanFactEvaluation, AllOf, AnyOf)), result.suggestions
    assert proof.fact_questions and all(q.answer_type == "boolean" for q in proof.fact_questions)
    original = {
        "target_version": VERSION,
        "allowed_versions": {VERSION},
        "rule_text": preset_clause_text(clause.customer, clause.identifier),
        "text_reader": proof_text_reader({VERSION: path}, group=batch),
    }
    checked = ProofChecker.verify_clause_proof(proof, field_criteria=clause.criteria_at(batch.audit_at, path.suffix), **original)
    assert checked.ok, checked.errors
    return proof, original


def confirm(proof, original, answers, status):
    checked = verify_fact_answer_proof(proof, answers, **original)
    assert checked.ok, checked.errors
    assert checked.proof is not None and checked.proof.status == status
    return checked.proof


def confirm_both(proof, original, field):
    (question,) = proof.fact_questions
    assert question.field == field
    passed = confirm(proof, original, {field: True}, "PASS")
    assert not passed.fact_questions
    failed = confirm(proof, original, {field: False}, "NG")
    assert not failed.fact_questions
    defects = [point for point in failed.proof_points() if isinstance(point, ScopeDefect)]
    assert any(source.file_version_id == question.file_version_id and source.locator == question.locator and source.kind == "visual" for defect in defects for source in defect.sources)
    return question


@pytest.fixture
def vision(monkeypatch):
    monkeypatch.setenv("PPAP_MODEL_VISION_MODEL", "controlled")
    monkeypatch.setenv("PPAP_MODEL_VISION_API_KEY", "controlled")
    monkeypatch.setenv("PPAP_MODEL_VISION_BASE_URL", "https://controlled.invalid")
    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", lambda *args, **kwargs: ConversionArtifact(success=False))
    calls = []

    def observe(values):
        def request(*, images, prompt, response_schema):
            properties = response_schema["schema"]["properties"]
            calls.append(tuple(properties))
            answer = {}
            for field, schema in properties.items():
                value = values[field]
                detail = {"reason": "章面文字尚未读清"} if field == "psw_stamp_ends_with_company" else {"excerpt": ""}
                if "items" not in schema:
                    answer[field] = {"value": value, **detail} if "reason" in detail else value
                    continue
                answer[field] = [
                    {
                        "scope": scope,
                        "value": value,
                        "sources": [{"image_index": 0, "bbox": [0, 0, 1, 1]}] if value is not None else [],
                        "covered_image_indices": [0],
                        "coverage": "complete" if value is not None else "unreadable",
                        **detail,
                    }
                    for scope in schema["items"]["properties"]["scope"]["enum"]
                ]
            return answer

        monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", request)
        return calls

    return observe


def warrant_pdf(path, pages=1):
    with fitz.open() as pdf:
        for index in range(pages):
            page = pdf.new_page()
            for x, y, text in (
                (30, 35, "零件提交保证书"),
                (30, 120, "提交原因"),
                (400, 595, "公司名称（公司章）"),
                (30, 640, "经授权的供方代表签字"),
                (405, 640, "日期"),
                (30, 725, "认可情况"),
            ):
                page.insert_text((x, y), text, fontname="china-s")
            page.insert_text((30, 80), f"WARRANT {index}")
            page.draw_polyline([(180, 640), (190, 632), (200, 640)])
            page.draw_rect((430, 610, 455, 630), color=(1, 0, 0))
        pdf.save(path)
    return path


@pytest.mark.parametrize("clause", [li_warrant_signatures, nio_warrant_signatures], ids=["L17:5", "N17:5"])
def test_psw_unread_signature_uses_frozen_pdf_region(tmp_path, vision, clause):
    calls = vision({"psw_stamp_present": True, "authorized_signature_present": None, "psw_reference_content": False})
    proof, original = verified(clause, warrant_pdf(tmp_path / "warrant.pdf"))
    assert calls
    calls.clear()
    question = confirm_both(proof, original, "psw-5-p1:authorized_signature_present")
    assert isinstance(question.locator, PdfPage) and question.locator.page == 1
    assert calls == []


def test_psw_company_ending_recomputes_with_authorization_known_absent(tmp_path, vision):
    calls = vision(
        {
            "psw_stamp_present": True,
            "psw_stamp_ends_with_company": None,
            "psw_reference_content": False,
            "authorization_table_present": False,
            "authorization_company_stamp_present": False,
        }
    )
    proof, original = verified(warrant_company, warrant_pdf(tmp_path / "warrant.pdf"))
    calls.clear()
    question = confirm_both(proof, original, "psw-3-p1:psw_stamp_ends_with_company")
    assert isinstance(question.locator, PdfPage) and question.locator.page == 1
    assert calls == []


def test_unverified_authorization_keeps_a_negative_company_answer_pending(tmp_path, vision):
    calls = vision(
        {
            "psw_stamp_present": True,
            "psw_stamp_ends_with_company": None,
            "psw_reference_content": False,
            "authorization_table_present": None,
            "authorization_company_stamp_present": None,
        }
    )
    proof, original = verified(warrant_company, warrant_pdf(tmp_path / "two-warrants.pdf", pages=2))
    first, second = proof.fact_questions
    calls.clear()
    partial = confirm(proof, original, {first.field: False, second.field: True}, "UNABLE")
    assert not partial.fact_questions
    assert {point.point_id for point in partial.proof_points()} == {"psw-3-p1:authorization"}
    assert confirm(proof, original, {first.field: True, second.field: True}, "PASS").fact_questions == ()
    assert calls == []


def test_psw_first_page_answer_leaves_second_page_unable(tmp_path, vision):
    calls = vision({"psw_stamp_present": True, "authorized_signature_present": None, "psw_reference_content": False})
    proof, original = verified(li_warrant_signatures, warrant_pdf(tmp_path / "two-warrants.pdf", pages=2))
    first, second = proof.fact_questions
    assert first.field == "psw-5-p1:authorized_signature_present" and first.locator.page == 1
    assert second.field == "psw-5-p2:authorized_signature_present" and second.locator.page == 2
    calls.clear()
    recovered = confirm(proof, original, {first.field: True}, "UNABLE")
    assert recovered.fact_questions == (second,)
    assert calls == []


def test_psw_submission_choice_short_circuits_and_prunes_question(tmp_path, vision):
    calls = vision({"submission_any_checked": None, "submission_other_present": None, "psw_reference_content": False})
    proof, original = verified(submission_reason, warrant_pdf(tmp_path / "warrant.pdf"))
    assert isinstance(proof.fact_evaluation, AnyOf)
    assert {q.field for q in proof.fact_questions} == {"psw-7-p1:submission_any_checked", "psw-7-p1:submission_other_present"}
    calls.clear()
    passed = confirm(proof, original, {"psw-7-p1:submission_any_checked": True}, "PASS")
    assert not passed.fact_questions
    failed = confirm(proof, original, {q.field: False for q in proof.fact_questions}, "NG")
    assert not failed.fact_questions
    assert calls == []


@pytest.mark.parametrize(
    ("clause", "model_field", "question_field"),
    [
        (report_seal, "seal", "seal"),
        (importance, "importance_single_option_checked", "importance"),
    ],
    ids=["L03:4", "L01:2"],
)
def test_visual_report_checks_accept_both_answers_on_an_empty_text_layer(tmp_path, vision, clause, model_field, question_field):
    calls = vision({model_field: None})
    path = tmp_path / "report.pdf"
    with fitz.open() as pdf:
        pdf.new_page().draw_rect((30, 30, 80, 60))
        pdf.save(path)
    proof, original = verified(clause, path)
    calls.clear()
    question = confirm_both(proof, original, question_field)
    assert isinstance(question.locator, PdfPage)
    assert original["text_reader"](VERSION, question.locator) in (None, "")
    assert calls == []


@pytest.mark.parametrize(
    ("clause", "rows", "unread", "question_field"),
    [
        (signed_form, ["测量比较报告", ["供应商", "UAES技术中心", "UAES测量部门", "UAES供应商质量开发工程师"]], "sign_0", "sign_0"),
        (
            packaging,
            ["包装方案", "零件号：PN1", "供应商名称：某公司", "包装基本要求：避免受潮", "本件专用防护要求：防止挤压", "每箱数量：8", "包装材料名称：纸板", "编制", "审核", "批准"],
            "seal",
            "seal",
        ),
    ],
    ids=["MCMP:1", "PKG:1"],
)
def test_form_marks_keep_the_unread_slots_own_original_cell(tmp_path, monkeypatch, clause, rows, unread, question_field):
    path = tmp_path / "form.xlsx"
    book = Workbook()
    for row in rows:
        book.active.append(row if isinstance(row, list) else [row])
    book.active.append(["签署区", "签署区另一栏"])
    book.save(path)
    book.close()

    def observe(item, fields, witness, **kwargs):
        values = {field: None if field == unread else True for field in fields}
        for field, value in values.items():
            address = f"{'A' if value is None else 'B'}{len(rows) + 1}"
            witness(
                {"kind": "xlsx_cell", "sheet": "Sheet", "cell": address, "fact": field, "observed_value": value, "coverage": "unreadable" if value is None else "complete"},
                "检查原件签署区",
                visual=True,
            )
        return values

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", observe)
    proof, original = verified(clause, path)
    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", lambda *args, **kwargs: pytest.fail("Answer reopened the visual reader"))
    question = confirm_both(proof, original, question_field)
    assert question.locator == ExcelCell(sheet="Sheet", cell=f"A{len(rows) + 1}")


@pytest.mark.parametrize(("clause", "field"), [(tooling_signatures, "编制"), (tooling_picture, "实物照片")], ids=["L10:5", "L10:4"])
def test_carrier_form_recomputes_coverage_at_the_original_label(tmp_path, monkeypatch, clause, field):
    path = tmp_path / "tooling.xlsx"
    book = Workbook()
    book.active.append(["模具清单"])
    book.active.append(["=UNKNOWN()", "审核", "王工"])
    book.save(path)
    book.close()
    locator = ExcelRange(sheet="Sheet", start="A2", end="A2")
    label = EvidenceSource(file_version_id=VERSION, kind="structure", locator=locator)
    area = PictureArea(label, None, "图形尚未读清")
    reviewer = EvidenceSource(file_version_id=VERSION, kind="structure", locator=ExcelCell(sheet="Sheet", cell="B2"))

    if clause is tooling_signatures:
        mark = EvidenceSource(file_version_id=VERSION, kind="structure", locator=ExcelCell(sheet="Sheet", cell="C2"))
        facts = {"编制": SignatureBox(area, Unread("签名栏尚未读清")), "审核": SignatureBox(PictureArea(reviewer, None), Read("王工", mark))}
        monkeypatch.setattr("audit.kernel.summary_reports.tooling_signatures", lambda carrier, roles: facts)
    else:
        monkeypatch.setattr("audit.kernel.summary_reports.tooling_photos", lambda carrier, roles: {field: area})
    proof, original = verified(clause, path)
    assert proof.scope is not None and proof.scope.checked == proof.scope.total - 1
    assert confirm_both(proof, original, field).locator == locator
    confirmed = confirm(proof, original, {field: True}, "PASS")
    assert confirmed.scope is not None and confirmed.scope.is_complete


def test_visual_question_needs_one_site_and_a_frozen_quote():
    first = EvidenceSource(file_version_id=VERSION, kind="structure", locator=ExcelCell(sheet="Sheet", cell="A1"))
    second = first.model_copy(update={"locator": ExcelCell(sheet="Sheet", cell="A2")})
    file = first.model_copy(update={"locator": FileSpan()})

    def build(sources, rule="签字", **kwargs):
        return boolean_visual_proof(point_id="sign", scope_label="签字栏", reason="看不清", requirement="签字栏有签字", absent_observation="签字栏没有签字", rule_quote=rule, sources=sources, **kwargs)

    for proof in (build(()), build((first, second)), build((file,)), build((first,), "  ")):
        assert proof.status == "UNABLE" and isinstance(proof.outcomes[0], Undetermined)
        assert not proof.fact_questions and proof.fact_evaluation is None
    duplicate = first.model_copy(update={"kind": "visual", "excerpt": "同一位置"})
    assert build((first, duplicate)).fact_questions[0].locator == first.locator
    explicit = build((first, second), question_source=second)
    assert explicit.fact_questions[0].when_false.sources == (second.model_copy(update={"kind": "visual"}),)


def test_excel_warrant_answer_uses_an_uncalculated_cell(tmp_path):
    path = tmp_path / "warrant.xlsx"
    book = Workbook()
    book.active.append(["=UNKNOWN()", "章"])
    book.save(path)
    book.close()
    site = EvidenceSource(file_version_id=VERSION, kind="structure", locator=ExcelCell(sheet="Sheet", cell="A1"))
    seal = EvidenceSource(file_version_id=VERSION, kind="visual", locator=ExcelCell(sheet="Sheet", cell="B1"))
    rule = "经授权的供方代表签字并加盖印章"
    proof = prove_psw_observation(5, {"authorized_signature_present": Unread("无法辨认", site), "psw_stamp_present": Read(True, seal)}, rule_text=rule)
    reader = proof_text_reader({VERSION: path})
    assert reader(VERSION, site.locator) is None and reader.locator_exists(VERSION, site.locator)
    original = {"target_version": VERSION, "allowed_versions": {VERSION}, "rule_text": rule, "text_reader": reader}
    baseline = ProofChecker.check_evidence(proof, **original)
    assert baseline.ok, baseline.errors
    assert confirm_both(proof, original, "psw:authorized_signature_present").locator == site.locator


def test_contradictory_stamp_facts_remain_a_gap_without_a_question():
    site = EvidenceSource(file_version_id=VERSION, kind="visual", locator=PdfPage(page=1))
    proof = prove_psw_observation(3, {"psw_stamp_present": Read(False, site), "psw_stamp_ending_text": Read("公司", site)}, rule_text="保证书应盖公司章")
    assert proof.status == "UNABLE" and not proof.fact_questions
