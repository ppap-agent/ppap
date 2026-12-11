"""Field identity and scope prevent evidence from a neighbouring field passing a rule."""

from importlib import import_module
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import fitz
import pytest
from audit.contracts import AuditInput, GroupContextInput
from audit.engine.checkers.dimension_measurement_policy import check_tolerance
from audit.engine.checkers.visual_facts import _pdf_images, _region_may_hold_stamp
from audit.engine.runtime import bind_runtime
from audit.standard_suites import predefined_directory_suites
from documents.ocr.observation import current_ocr_observation
from documents.original import Original
from openpyxl import Workbook
from openpyxl.drawing.image import Image as WorkbookImage
from PIL import Image, ImageDraw


def _psw_clause(company: str, number: int):
    leaf = "L17" if company == "li" else "N17"
    suite = next(item for item in predefined_directory_suites() if item.source_path == f"{company}/{leaf}")
    fn_name = suite.entrypoints[f"{leaf}:{number}"].split(":", 1)[1]
    return getattr(import_module(f"audit.checkers.{company}.{leaf}.checker"), fn_name)


@pytest.mark.parametrize("company", ["li", "nio"])
def test_company_stamp_and_printed_name_cannot_fill_the_supplier_signature(tmp_path, company):
    path = tmp_path / "warrant.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "零件提交保证书"
    sheet["A25"] = "经授权的供方代表签字"
    sheet["D25"] = "日期"
    sheet["A26"] = "代表印刷体姓名"
    sheet["B26"] = "张工"
    sheet["H22"] = "公司名称（公司章）"
    image = Image.new("RGB", (300, 300), "white")
    ImageDraw.Draw(image).ellipse((100, 100, 230, 230), outline=(220, 0, 0), width=18)
    encoded = BytesIO()
    image.save(encoded, format="PNG")
    sheet.add_image(WorkbookImage(encoded), "H23")
    book.save(path)
    book.close()
    clause_5 = _psw_clause(company, 5)
    with bind_runtime(None):
        result = clause_5(Original("warrant", path))
    assert result.status == "NG"
    assert "签字" in result.suggestions


def test_submission_choices_crop_stops_before_submission_results(tmp_path):
    path = tmp_path / "warrant.pdf"
    with fitz.open() as book:
        page = book.new_page(width=600, height=800)
        for y, text in ((100, "提交原因"), (130, "□首次提交"), (220, "提交结果"), (250, "☑尺寸测量")):
            page.insert_text((40, y), text, fontname="china-s", fontsize=12)
        book.save(path)
    images, context = _pdf_images(SimpleNamespace(file_url=str(path), audit_id="warrant"), [1], "frozen", {"submission_any_checked": "提交原因实际选中"})
    assert "首次提交" in context["pdf:1"]
    assert "提交结果" not in context["pdf:1"]
    assert all(image.locator["bbox"][3] <= 220 for image in images)


def test_explicit_measurement_unit_cannot_be_discarded():
    result = check_tolerance("10±0.5mm", ("10kg",), "OK", "卡尺")
    assert result.status != "PASS"
    assert "单位" in result.reason


@pytest.mark.parametrize("part,plan_operation,expected", [("P0019", "10", "NG"), ("P001", "100", "NG"), ("P001", "10", "PASS")])
def test_part_and_operation_numbers_bind_the_corresponding_records(tmp_path, part, plan_operation, expected):
    import hashlib

    paths = []
    for name, part_no, headers in (("控制计划", "P001", ["零件/工序号", "工序名称", "产品", "过程", "特殊特性分类", "控制方法", "频率"]), ("过程流程图", part, ["工序号", "工序名称"])):
        path = tmp_path / (name + ".xlsx")
        book = Workbook()
        sheet = book.active
        sheet.title = name
        sheet.append(["零件号", part_no])
        for col, text in enumerate(headers, 1):
            sheet.cell(4, col, text)
        sheet.cell(5, 1, plan_operation if name == "控制计划" else "10")
        sheet.cell(5, 2, "切割")
        book.save(path)
        book.close()
        paths.append(path)
    flow_sha = hashlib.sha256(paths[1].read_bytes()).hexdigest()
    flow = AuditInput(audit_id="flow", file_url=str(paths[1]), file_metadata={"source_sha256": flow_sha})
    context = GroupContextInput(by_doc_type={"过程流程图": [flow]}, by_audit_id={"flow": flow})
    suite = next(item for item in predefined_directory_suites() if item.source_path == "nio/N03")
    clause_fn = getattr(import_module("audit.checkers.nio.N03.checker"), suite.entrypoints["N03:6"].split(":", 1)[1])
    with bind_runtime(None):
        result = clause_fn(Original("plan", paths[0]), context)
    assert result.status == expected
    if expected == "PASS":
        assert {source.file_version_id for source in result.evidence.sources} == {"flow", "plan"}
        from openpyxl import load_workbook

        changed = load_workbook(paths[1])
        changed.active["B1"] = "P0019"
        changed.save(paths[1])
        changed.close()
        with bind_runtime(None):
            stale = clause_fn(Original("plan", paths[0]), context)
        assert stale.status == "ERR"
        assert "冻结关联资料已变化" in stale.suggestions


@pytest.mark.parametrize("measurement,unit,expected", [("1cm", "mm", "PASS"), ("0.01m", "mm", "PASS"), ("10kg", "mm", "NG"), ("10furlong", "mm", "UNABLE")])
def test_measurement_units_use_the_bound_record_unit(measurement, unit, expected):
    assert check_tolerance("10±0.5", (measurement,), "OK", "卡尺", unit=unit).status == expected


def test_standard_and_header_units_keep_their_own_meaning():
    assert check_tolerance("10±0.5mm", (1,), "OK", "卡尺", unit="cm").status == "PASS"
    assert check_tolerance("10±0.5mm", (1.1,), "OK", "卡尺", unit="cm").status == "NG"
    assert check_tolerance("10±0.5mm", (1,), "OK", "卡尺", unit="kg").status == "NG"
    assert check_tolerance("等级2级", ("OK",), "OK", "检具").status == "PASS"
    assert check_tolerance("10±0.5mm", ("10min",), "OK", "卡尺").status == "NG"


@pytest.mark.parametrize("failed", [False, True])
def test_overlapping_rules_reuse_the_same_located_fact_or_failure(tmp_path, monkeypatch, failed):
    from audit.engine.checkers.excel_field_evidence import observe_excel_region

    for key, value in {"PPAP_MODEL_VISION_MODEL": "controlled", "PPAP_MODEL_VISION_API_KEY": "controlled", "PPAP_MODEL_VISION_BASE_URL": "https://ocr.invalid/v1"}.items():
        monkeypatch.setenv(key, value)
    path = tmp_path / "stamp.xlsx"
    book = Workbook()
    book.active["A1"] = "公司章"
    book.save(path)
    png = BytesIO()
    Image.new("RGB", (100, 100), "white").save(png, format="PNG")
    monkeypatch.setattr("documents.excel.visual.render_xlsx_field", lambda *args, **kwargs: png.getvalue())
    calls = []

    def read(**request):
        if current_ocr_observation() != 2:
            calls.append(request)
        if failed:
            raise TimeoutError("controlled failure")
        return {"psw_stamp_present": True, "psw_stamp_ending_text": "公司"}

    cache = {}
    audit = AuditInput(audit_id="stamp", file_url=str(path))
    all_fields = {"psw_stamp_present": "实际盖章", "psw_stamp_ending_text": "实际印章末尾汉字"}
    try:
        with bind_runtime(SimpleNamespace(read_ocr_visual_facts=read)):
            for fields in (all_fields, {"psw_stamp_present": "实际盖章"}):
                if failed:
                    with pytest.raises(TimeoutError):
                        observe_excel_region(audit, book.active, "A1:B1", fields, ("公司章",), cache=cache, witness=lambda *a, **k: None)
                else:
                    facts = observe_excel_region(audit, book.active, "A1:B1", fields, ("公司章",), cache=cache, witness=lambda *a, **k: None)
                    assert facts["psw_stamp_present"] is True
        assert len(calls) == 1
    finally:
        book.close()


@pytest.mark.parametrize("company", ["li", "nio"])
@pytest.mark.parametrize(("heading_row", "control_row", "expected"), [(12, 33, "NG"), (70, 72, "PASS")])
def test_submission_reason_uses_its_labelled_section_after_rows_move(tmp_path, monkeypatch, company, heading_row, control_row, expected):
    from audit.engine.rule_engine.excel_ops import DefaultExcelOps

    path = tmp_path / "moved-submission.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "零件提交保证书"
    sheet.cell(heading_row, 1, "提交原因")
    sheet.cell(heading_row + 1, 2, "首次提交")
    sheet.cell(heading_row + 4, 1, "提交结果")
    sheet.cell(control_row, 2, "尺寸测量" if expected == "NG" else "首次提交")
    workbook.save(path)
    workbook.close()
    monkeypatch.setattr(DefaultExcelOps, "get_checkbox_controls", lambda *args, **kwargs: [(control_row, 2, True)])
    clause_7 = _psw_clause(company, 7)
    with bind_runtime(None):
        result = clause_7(Original("moved-reason", path))
    assert result.status == expected


@pytest.mark.parametrize("company", ["li", "nio"])
def test_unlabelled_disposition_control_cannot_imply_approval(tmp_path, monkeypatch, company):
    from audit.engine.rule_engine.excel_ops import DefaultExcelOps

    path = tmp_path / "unlabelled-disposition.xlsx"
    workbook = Workbook()
    workbook.active.title = "零件提交保证书"
    workbook.active["A60"] = "认可情况"
    workbook.save(path)
    workbook.close()
    monkeypatch.setattr(DefaultExcelOps, "get_checkbox_controls", lambda *args, **kwargs: [(60, 3, True)])
    clause_9 = _psw_clause(company, 9)
    with bind_runtime(None):
        result = clause_9(Original("unlabelled-disposition", path))
    assert result.status == "UNABLE"


def test_submission_reason_sends_each_small_box_enlarged_beside_its_label():
    source = Path(__file__).resolve().parents[3].joinpath("assets", "li", "samples", "extra", "零件提交保证书", "16-零件提交保证书-上海亚大.pdf")
    images, _ = _pdf_images(SimpleNamespace(file_url=str(source), audit_id="v"), [2], "a" * 64, {"submission_any_checked", "submission_other_present"})
    section, *options = images
    assert section.locator["context"] is True
    assert len(options) == 10
    assert all(view.locator["located_region"] is True and view.locator["context"] is False for view in options)
    assert all(view.width >= 800 for view in options)


@pytest.mark.parametrize(
    ("mark", "expected"),
    [
        (lambda page: None, False),
        (lambda page: page.draw_rect(fitz.Rect(20, 20, 200, 200), color=(0, 0, 0), fill=(1, 1, 1)), False),
        (lambda page: page.insert_text((50, 50), "Name", color=(0, 0, 0)), False),
        (lambda page: page.insert_image(fitz.Rect(50, 50, 150, 150), pixmap=fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 20, 20))), True),
        (lambda page: page.draw_circle((100, 100), 40, color=(0, 0, 0)), True),
        (lambda page: page.draw_rect(fitz.Rect(50, 50, 150, 150), color=(1, 0, 0)), True),
        (lambda page: page.insert_text((50, 50), "Seal", color=(1, 0, 0)), True),
        (lambda page: page.add_stamp_annot(fitz.Rect(50, 50, 150, 150)), True),
    ],
    ids=["blank", "black-rectangle", "black-text", "image", "curve", "red-rectangle", "red-text", "annotation"],
)
def test_only_form_structure_counts_as_an_empty_stamp_region(mark, expected):
    with fitz.open() as document:
        page = document.new_page(width=300, height=300)
        mark(page)
        assert _region_may_hold_stamp(page, page.rect) is expected
        assert _region_may_hold_stamp(page, fitz.Rect(250, 250, 300, 300)) is False
