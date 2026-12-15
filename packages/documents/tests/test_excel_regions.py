"""Text-located Excel fields preserve the original archive and marker geometry."""

import io
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import fitz
import pytest
from documents.excel import visual
from documents.excel.loader import ExcelLoader, ExcelLoadOptions
from documents.excel.pictures import xlsx_pictures
from documents.extractors.excel import ExcelExtractor
from documents.files.text_rows import original_text, worksheet_rows
from documents.original import Original
from documents.table.reader import displayed_excel_error, effective
from openpyxl import Workbook
from PIL import Image


def converted_book() -> bytes:
    book = Workbook()
    book.active.title = "cover"
    book.active["A1"] = "cover page"
    target = book.create_sheet("requested ' header")
    target["A1"] = "original header"
    target["D13"] = "body outside requested rows"
    book.create_sheet("other")
    stream = io.BytesIO()
    book.save(stream)
    book.close()
    with zipfile.ZipFile(stream, "a") as archive:
        archive.writestr("xl/drawings/drawing1.xml", b"original drawing bytes and order")
    return stream.getvalue()


def test_print_copy_selects_named_sheet_and_field_without_rebuilding_drawings():
    original = converted_book()
    result = visual._region_print_copy(original, sheet_name="requested ' header", cell_range="A4:D4", max_bytes=1000000)
    with zipfile.ZipFile(io.BytesIO(original)) as before, zipfile.ZipFile(io.BytesIO(result)) as after:
        workbook = ET.fromstring(after.read("xl/workbook.xml"))
        sheets = workbook.find(f"{{{visual._MAIN}}}sheets")
        assert [(sheet.get("name"), sheet.get("state")) for sheet in sheets] == [("cover", "hidden"), ("requested ' header", "visible"), ("other", "hidden")]
        areas = workbook.findall(f"{{{visual._MAIN}}}definedNames/{{{visual._MAIN}}}definedName")
        assert [(area.get("localSheetId"), area.text) for area in areas] == [("1", "'requested '' header'!$A$4:$D$4")]
        for name in before.namelist():
            if name not in {"xl/workbook.xml", "xl/worksheets/sheet2.xml"}:
                assert after.read(name) == before.read(name)
        target = ET.fromstring(after.read("xl/worksheets/sheet2.xml"))
        assert target.find(f"{{{visual._MAIN}}}pageSetup").get("fitToWidth") == "1"
        assert target.find(f"{{{visual._MAIN}}}pageSetup").get("fitToHeight") == "1"


def test_print_copy_cannot_choose_first_sheet_when_requested_sheet_is_missing():
    with pytest.raises(visual.ExcelRegionRenderError) as error:
        visual._region_print_copy(converted_book(), sheet_name="missing", cell_range="A4:D4", max_bytes=1000000)
    assert error.value.code == "sheet_binding_failed"


def in_cell_workbook(merged=False):
    from xlsxwriter import Workbook as DrawingWorkbook

    stream, png = io.BytesIO(), io.BytesIO()
    Image.new("RGB", (16, 16)).save(png, "PNG")
    with DrawingWorkbook(stream, {"in_memory": True}) as book:
        book.add_worksheet("other").write("C3", "text")
        sheet = book.add_worksheet("form")
        if merged:
            sheet.merge_range("C3:D4", "", book.add_format({"align": "center"}))
        sheet.embed_image("C3", "mark.png", {"image_data": png})
        sheet.write_formula("E3", '=VALUE("text")', None, "#VALUE!")
    return stream.getvalue()


@pytest.mark.parametrize("merged", [False, True])
def test_in_cell_image_only_affects_its_own_sheet_and_cell_area(tmp_path, merged):
    data = in_cell_workbook(merged)
    assert visual.has_region_graphics(data, sheet_name="form", cell_range=None)
    assert visual.has_region_graphics(data, sheet_name="form", cell_range="B2:C3")
    assert visual.has_region_graphics(data, sheet_name="form", cell_range="D4") is merged
    assert not visual.has_region_graphics(data, sheet_name="form", cell_range="E3:F5")
    assert not visual.has_region_graphics(data, sheet_name="other", cell_range=None)
    path = tmp_path / "embedded.xlsx"
    path.write_bytes(data)
    other, form = Original("input", path).snapshot["tables"]
    assert not other.get("visual_evidence")
    (mark,) = form["visual_evidence"]
    area = [3, 3, 4, 4] if merged else [3, 3, 3, 3]
    assert mark["range"] == area and not mark["content_observed"]
    assert mark["source"]["part"] == "xl/worksheets/sheet2.xml"
    assert effective(form, 3, 3)["state"] == "unknown_visual_evidence"
    assert (effective(form, 4, 4)["state"] == "unknown_visual_evidence") is merged
    assert displayed_excel_error(effective(form, 3, 3)) is None
    assert displayed_excel_error(effective(form, 3, 5)) == "#VALUE!"
    assert [region for region, _ in xlsx_pictures(str(path), "form")] == [tuple(area)]


def test_in_cell_image_is_not_formula_error_text(tmp_path):
    path = tmp_path / "embedded.xlsx"
    data = in_cell_workbook()
    path.write_bytes(data)
    text = ExcelExtractor().extract_text(data)
    assert text.count("#VALUE!") == 1 and 'address="E3">#VALUE!' in text
    assert original_text(str(path)) == "text\n#VALUE!"
    rows = {sheet: list(content) for sheet, content in worksheet_rows(str(path))}
    assert rows["form"][2][2:] == ("", "", "#VALUE!")


def test_unlocated_in_cell_image_has_no_invented_footprint(tmp_path):
    path = tmp_path / "unknown.xlsx"
    with zipfile.ZipFile(io.BytesIO(in_cell_workbook())) as source, zipfile.ZipFile(path, "w") as target:
        for name in source.namelist():
            content = source.read(name)
            if name == "xl/worksheets/sheet2.xml":
                sheet = ET.fromstring(content)
                del sheet.find(".//{*}c[@vm]").attrib["r"]
                sheet.find(".//{*}c[@r='E3']").set("vm", "1")  # Metadata does not make the actual formula disappear.
                content = ET.tostring(sheet)
            target.writestr(name, content)
    other, form = Original("input", path).snapshot["tables"]
    assert not other.get("visual_evidence")
    assert form["visual_evidence"][0]["range"] is None
    assert effective(form, 3, 1)["state"] == "unknown_visual_evidence"
    assert displayed_excel_error(effective(form, 3, 5)) == "#VALUE!"
    assert visual.has_region_graphics(path.read_bytes(), sheet_name="form", cell_range="E1")


def test_xls_cells_come_from_the_original_without_libreoffice(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("cell reads must not convert the workbook")

    monkeypatch.setattr("documents.excel.legacy.convert_excel", refuse)
    source = Path(__file__).resolve().parents[3] / "assets" / "nio" / "samples" / "Cetus Spoiler-有特殊特性清单" / "控制计划 -CETUS.xls"
    workbook = ExcelLoader.load_workbook(str(source), options=ExcelLoadOptions(data_only=False))
    try:
        assert workbook.sheetnames == ["扰流板"]
        assert workbook["扰流板"]["A9"].value == "CETUS扰流板"
    finally:
        workbook.close()


def test_only_rendering_converts_an_xls_source(monkeypatch):
    calls = []

    def convert(content, **kwargs):
        calls.append(content)
        return b"PK-converted"

    monkeypatch.setattr(visual, "convert_excel", convert)
    visual.renderable_xlsx.cache_clear()
    original = ExcelLoader.OLE_MAGIC + b"controlled binary source"
    assert visual.renderable_xlsx(original) == b"PK-converted"
    assert visual.renderable_xlsx(b"PK-xlsx") == b"PK-xlsx"
    assert calls == [original]
    visual.renderable_xlsx.cache_clear()


def test_render_crops_text_and_its_marker_instead_of_a_fixed_header(monkeypatch):
    with fitz.open() as document:
        page = document.new_page(width=600, height=800)
        page.insert_text((100, 400), "Production", fontsize=12)
        page.draw_rect((175, 388, 188, 401), fill=(0, 0, 0))
        pdf = document.tobytes()
    monkeypatch.setattr(visual, "convert_excel", lambda *a, **kw: pdf)
    png = visual.render_xlsx_field(converted_book(), sheet_name="requested ' header", cell_range="A4:D4", keywords=("Production",))
    with Image.open(io.BytesIO(png)) as image:
        assert image.width < 1200 and image.height < 400
        # The black marker is retained to the right of the locating text.
        gray = image.convert("L")
        assert min(gray.crop((gray.width // 2, 0, gray.width, gray.height)).getdata()) == 0
