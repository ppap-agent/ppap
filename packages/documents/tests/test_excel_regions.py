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


def test_xlsx_pictures_extracts_group_shapes_ole_previews_and_vml_images(tmp_path):
    book = Workbook()
    ws = book.active
    ws.title = "form"
    ws["A1"] = "header"
    path = tmp_path / "complex_carriers.xlsx"
    book.save(path)
    book.close()

    grp_bytes = io.BytesIO()
    Image.new("RGB", (6, 6), "red").save(grp_bytes, "PNG")
    ole_bytes = io.BytesIO()
    Image.new("RGB", (6, 6), "green").save(ole_bytes, "PNG")
    vml_bytes = io.BytesIO()
    Image.new("RGB", (6, 6), "blue").save(vml_bytes, "PNG")

    sheet_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
               xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
               xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"
               xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing">
      <sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>header</t></is></c></row></sheetData>
      <drawing r:id="rIdDraw"/>
      <legacyDrawing r:id="rIdVml"/>
      <oleObjects>
        <mc:AlternateContent>
          <mc:Choice Requires="x14">
            <oleObject progId="AcroExch.Document" shapeId="1025">
              <objectPr r:id="rIdOlePrev">
                <anchor moveWithCells="1">
                  <from><xdr:col>2</xdr:col><xdr:row>1</xdr:row></from>
                  <to><xdr:col>3</xdr:col><xdr:row>2</xdr:row></to>
                </anchor>
              </objectPr>
            </oleObject>
          </mc:Choice>
          <mc:Fallback>
            <oleObject progId="AcroExch.Document" shapeId="1025"/>
          </mc:Fallback>
        </mc:AlternateContent>
      </oleObjects>
    </worksheet>"""
    sheet_rels = """<?xml version="1.0" encoding="UTF-8"?>
    <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
      <Relationship Id="rIdDraw" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" Target="../drawings/drawing1.xml"/>
      <Relationship Id="rIdVml" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/vmlDrawing" Target="../drawings/vmlDrawing1.vml"/>
      <Relationship Id="rIdOlePrev" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/ole_preview.png"/>
    </Relationships>"""
    drawing_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
              xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
              xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
      <xdr:twoCellAnchor>
        <xdr:from><xdr:col>0</xdr:col><xdr:row>0</xdr:row></xdr:from>
        <xdr:to><xdr:col>1</xdr:col><xdr:row>1</xdr:row></xdr:to>
        <xdr:grpSp>
          <xdr:pic><xdr:blipFill><a:blip r:embed="rIdGrp"/></xdr:blipFill></xdr:pic>
        </xdr:grpSp>
        <xdr:clientData/>
      </xdr:twoCellAnchor>
    </xdr:wsDr>"""
    drawing_rels = """<?xml version="1.0" encoding="UTF-8"?>
    <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
      <Relationship Id="rIdGrp" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/grp.png"/>
    </Relationships>"""
    vml_xml = """<xml xmlns:v="urn:schemas-microsoft-com:vml"
                      xmlns:o="urn:schemas-microsoft-com:office:office"
                      xmlns:x="urn:schemas-microsoft-com:office:excel">
      <v:shape id="_x0000_s1025"><x:ClientData ObjectType="Pict"><x:Anchor>2, 0, 1, 0, 3, 0, 2, 0</x:Anchor></x:ClientData></v:shape>
      <v:shape id="_x0000_s1030">
        <v:imagedata o:relid="rIdVmlImg"/>
        <x:ClientData ObjectType="Pict"><x:Anchor>4, 0, 5, 0, 6, 0, 7, 0</x:Anchor></x:ClientData>
      </v:shape>
      <v:shape id="_x0000_s1099">
        <x:ClientData ObjectType="Note"><x:Anchor>0, 0, 0, 0, 1, 0, 1, 0</x:Anchor></x:ClientData>
      </v:shape>
    </xml>"""
    vml_rels = """<?xml version="1.0" encoding="UTF-8"?>
    <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
      <Relationship Id="rIdVmlImg" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/vml.png"/>
    </Relationships>"""

    raw = path.read_bytes()
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as src, zipfile.ZipFile(out, "w") as dst:
        for item in src.namelist():
            if item == "xl/worksheets/sheet1.xml":
                continue
            dst.writestr(item, src.read(item))
        dst.writestr("xl/worksheets/sheet1.xml", sheet_xml)
        dst.writestr("xl/worksheets/_rels/sheet1.xml.rels", sheet_rels)
        dst.writestr("xl/drawings/drawing1.xml", drawing_xml)
        dst.writestr("xl/drawings/_rels/drawing1.xml.rels", drawing_rels)
        dst.writestr("xl/drawings/vmlDrawing1.vml", vml_xml)
        dst.writestr("xl/drawings/_rels/vmlDrawing1.vml.rels", vml_rels)
        dst.writestr("xl/media/grp.png", grp_bytes.getvalue())
        dst.writestr("xl/media/ole_preview.png", ole_bytes.getvalue())
        dst.writestr("xl/media/vml.png", vml_bytes.getvalue())
    path.write_bytes(out.getvalue())

    extracted = xlsx_pictures(str(path), "form")
    assert extracted == [
        ((1, 1, 2, 2), grp_bytes.getvalue()),
        ((2, 3, 3, 4), ole_bytes.getvalue()),
        ((6, 5, 8, 7), vml_bytes.getvalue()),
    ]
    assert visual.has_region_graphics(path.read_bytes(), sheet_name="form", cell_range=None)


def test_biff_dib_and_metafile_blip_helpers_decode_streams():
    import struct
    import zlib

    from documents.excel.pictures import _dib_to_bmp, _metafile_blip

    bmp_buf = io.BytesIO()
    Image.new("RGB", (4, 4), "purple").save(bmp_buf, "BMP")
    bmp_raw = bmp_buf.getvalue()
    rebuilt = _dib_to_bmp(bmp_raw[14:])
    assert rebuilt is not None
    with Image.open(io.BytesIO(rebuilt)) as img:
        assert img.size == (4, 4)

    emf_payload = b"EMF-VECTOR-PAYLOAD-TEST"
    compressed = zlib.compress(emf_payload)
    header = struct.pack("<i4iiiIBB", len(emf_payload), 0, 0, 100, 100, 100, 100, len(compressed), 0, 0xFE)
    blob = (b"\x11" * 16) + header + compressed
    assert _metafile_blip(blob, 0x3D4) == emf_payload
