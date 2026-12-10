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
    assert {p.point_id for p in result.diagnostic_points} >= {"slot:编制", "slot:批准"}
    assert all(source in result.evidence.sources for point in result.diagnostic_points for source in point.sources)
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
    assert any(p.point_id.startswith("content:") for p in result.diagnostic_points)
    assert not any(p.point_id.startswith("sign:") for p in result.diagnostic_points)
    assert not result.diagnostic_complete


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


def _observe_all_signed(monkeypatch):
    def observe(item, fields, witness, **kwargs):
        witness({"kind": "pdf_page", "page": 1} if str(item.file_url).endswith(".pdf") else {"kind": "file_version", "part": "签署区"}, "检查供应商签署区", visual=True)
        return dict.fromkeys(fields, True)

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", observe)
    monkeypatch.setattr("audit.engine.checkers.visual_facts.read_original_pdf_visual_facts", observe)


@pytest.mark.parametrize("label", ["Made by:", "Prepared By"])
def test_english_preparer_label_is_the_supplier_preparer(form, monkeypatch, label):
    path = form([*BODY, label, "审核", "批准"])
    _observe_all_signed(monkeypatch)
    result = required_content_and_marks(path)
    assert result.status == "PASS", result.suggestions


REVISION_HEAD = ["修订", "日期", "修改内容", "Made by"]
REVISION_ROW = ["A", "2026-01-01", "首次发布", "张三"]


@pytest.mark.parametrize("suffix", ["docx", "xlsx", "pdf"])
def test_revision_record_reviser_is_not_the_preparer_sign_off(tmp_path, monkeypatch, suffix):
    path = tmp_path / f"包装方案.{suffix}"
    if suffix == "docx":
        doc = Document()
        for text in BODY:
            doc.add_paragraph(text)
        table = doc.add_table(rows=2, cols=4)
        for row, values in zip(table.rows, (REVISION_HEAD, REVISION_ROW), strict=True):
            for cell, value in zip(row.cells, values, strict=True):
                cell.text = value
        for text in ("审核", "批准"):
            doc.add_paragraph(text)
        doc.save(path)
    elif suffix == "xlsx":
        book = Workbook()
        for row, text in enumerate(BODY, 1):
            book.active.cell(row, 1, text)
        for row, values in ((len(BODY) + 2, REVISION_HEAD), (len(BODY) + 3, REVISION_ROW)):
            for column, value in enumerate(values, 1):
                book.active.cell(row, column, value)
        book.active.cell(len(BODY) + 5, 1, "审核")
        book.active.cell(len(BODY) + 6, 1, "批准")
        book.save(path)
        book.close()
    else:
        with fitz.open() as pdf:
            page = pdf.new_page()
            for index, text in enumerate(BODY):
                page.insert_text((30, 35 + 30 * index), text, fontname="china-s", fontsize=11)
            for row, values in enumerate((REVISION_HEAD, REVISION_ROW)):
                for column, value in enumerate(values):
                    cell = fitz.Rect(30 + 120 * column, 300 + 30 * row, 150 + 120 * column, 330 + 30 * row)
                    page.draw_rect(cell, color=(0, 0, 0), width=1)
                    page.insert_text((cell.x0 + 5, cell.y0 + 20), value, fontname="china-s", fontsize=11)
            for index, text in enumerate(("审核", "批准")):
                page.insert_text((30, 450 + 30 * index), text, fontname="china-s", fontsize=11)
            pdf.save(path)
    _observe_all_signed(monkeypatch)
    result = required_content_and_marks(path)
    assert result.status == "NG", result.suggestions
    assert "原件中没有“编制”签署栏" in result.suggestions


def test_untitled_form_does_not_claim_unread_blocks_missing(form, monkeypatch):
    # Without the title, unclassified prose is not read after the proved failure; its blocks are not reported missing.
    body = ["包装规范", "零件号：PN1", "外包装材料：纸箱600×400×300、PE袋、EPE隔板"]
    path = form([*body, *SIGNATURES])
    monkeypatch.setattr("audit.checker_lib.uaes.packaging.read_body_blocks", lambda *a: pytest.fail("no body read after a proved failure"))
    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", lambda item, fields, witness, **kw: {f: True for f in fields})
    monkeypatch.setattr("audit.engine.checkers.visual_facts.read_original_pdf_visual_facts", lambda item, fields, witness, **kw: {f: True for f in fields})
    result = required_content_and_marks(path)
    assert result.status == "NG"
    assert "含“包装方案”的文件内容标题" in result.suggestions and "实质内容" not in result.suggestions
    assert not result.diagnostic_complete
