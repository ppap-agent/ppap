"""Verify every independent requirement of the UAES packaging clause against the submitted form."""

import json

import fitz
import pytest
from audit.checkers.uaes.U09.checker import required_content_and_marks
from docx import Document
from openpyxl import Workbook

BODY = ["包装方案", "零件号：PN1", "供应商名称：某公司", "包装基本要求：避免受潮", "本件专用防护要求：防止挤压", "每箱数量：8", "包装材料名称：纸板"]
SIGNATURES = ["编制", "审核", "批准"]


@pytest.fixture(params=["docx", "xlsx", "pdf"])
def form(request, tmp_path):
    path = tmp_path / f"包装方案.{request.param}"

    def save(labels):
        if request.param == "docx":
            doc = Document()
            for text in labels:
                doc.add_paragraph(text)
            doc.save(path)
        elif request.param == "pdf":
            with fitz.open() as doc:
                page = doc.new_page()
                for index, text in enumerate(labels):
                    page.insert_text((30, 35 + 35 * index), text, fontname="china-s", fontsize=11)
                doc.save(path)
        else:
            book = Workbook()
            for text in labels:
                book.active.append([text])
            book.save(path)
            book.close()
        return path

    return save


def test_missing_content_and_missing_signoff_are_both_reported(form):
    result = required_content_and_marks(form(["包装方案"]))
    assert result.status == "NG"
    assert "“包装材料清单”实质内容" in result.suggestions and "没有供应商编制、审核、批准签署栏" in result.suggestions
    assert result.checks_performed >= 2
    assert all(json.loads(s.locator)["file_version_id"].startswith("包装方案.") for s in result.evidence.sources)


@pytest.mark.parametrize(
    ("body", "marks", "status", "phrases"),
    [
        (BODY, {}, "PASS", ["六个内容块均有实际内容", "签署区有印章"]),
        (["包装方案"], {"sign_0": False, "sign_1": None, "seal": False}, "NG", ["“包装材料清单”实质内容", "“编制”栏没有手写签字", "没有受控印章或公章", "尚未从原件核实“审核”栏手写签字"]),
        (BODY, {"seal": None}, "UNABLE", ["尚未从原件核实签署区"]),
        (BODY, {"sign_2": False}, "NG", ["“批准”栏没有手写签字"]),
    ],
)
def test_independent_findings_and_unverified_marks(form, monkeypatch, body, marks, status, phrases):
    path = form([*body, *SIGNATURES, "客户审批"])

    def observe(item, fields, witness, **kwargs):
        assert len(fields) == 4
        area = {"kind": "docx_paragraph", "paragraph": len(body) + 1} if path.suffix == ".docx" else {"kind": "xlsx_cell", "sheet": "Sheet", "cell": f"A{len(body) + 1}"}
        if path.suffix == ".pdf":
            area = {"kind": "pdf_page", "page": 1}
        witness(area, "检查供应商签署区", visual=True)
        return {field: marks.get(field, True) for field in fields}

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", observe)
    monkeypatch.setattr("audit.engine.checkers.visual_facts.read_original_pdf_visual_facts", observe)
    result = required_content_and_marks(path)
    assert result.status == status
    assert all(text in result.suggestions for text in phrases)
    assert result.checks_performed == len(result.evidence.sources)
    assert any(item.kind == "visual" for item in result.evidence.sources)
    if marks.get("seal", True) is None:
        assert "没有受控印章" not in result.suggestions


def test_customer_approval_field_cannot_supply_the_supplier_approval(form, monkeypatch):
    path = form([*BODY, "编制", "审核", "客户 批准"])

    def without_source(item, fields, witness, **kwargs):
        return dict.fromkeys(fields, True)

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", without_source)
    monkeypatch.setattr("audit.engine.checkers.visual_facts.read_original_pdf_visual_facts", without_source)
    result = required_content_and_marks(path)
    assert result.status == "NG" and "没有“批准”签署栏" in result.suggestions


def test_content_citations_cannot_prove_an_unlocated_signature_read(form, monkeypatch):
    path = form([*BODY, *SIGNATURES])

    def without_source(item, fields, witness, **kwargs):
        return dict.fromkeys(fields, True)

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", without_source)
    monkeypatch.setattr("audit.engine.checkers.visual_facts.read_original_pdf_visual_facts", without_source)
    result = required_content_and_marks(path)
    assert result.status == "UNABLE" and "缺少可定位的原件依据" in result.suggestions


def test_confirmed_missing_content_survives_a_technical_signature_failure(form, monkeypatch):
    path = form(["包装方案", *SIGNATURES])

    def fail(*args, **kwargs):
        from documents.model_access import ModelUnavailable

        raise ModelUnavailable("model_request_failed")

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", fail)
    monkeypatch.setattr("audit.engine.checkers.visual_facts.read_original_pdf_visual_facts", fail)
    result = required_content_and_marks(path)
    assert result.status == "NG"
    assert "“包装材料清单”实质内容" in result.suggestions and "签字和印章未能读取" in result.suggestions
    assert "没有手写签字" not in result.suggestions


def test_image_only_pdf_does_not_establish_absence(tmp_path):
    from io import BytesIO

    from PIL import Image

    path = tmp_path / "扫描包装方案.pdf"
    stream = BytesIO()
    Image.new("RGB", (120, 180), "white").save(stream, format="PNG")
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_image(page.rect, stream=stream.getvalue())
        pdf.save(path)
    result = required_content_and_marks(path)
    assert result.status == "UNABLE"
    assert "尚未核实供应商" in result.suggestions and "原件中没有" not in result.suggestions
    assert any(json.loads(source.locator).get("page") == 1 for source in result.evidence.sources)
