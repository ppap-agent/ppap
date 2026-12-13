"""PSW DOCX rules consume real Word structures and embedded image inputs."""

from copy import deepcopy
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import pytest
from audit.contracts import AuditInput, RuleInput
from audit.customer_leaves import leaf_rules
from audit.engine.runtime import bind_runtime
from audit.kinds import PpapDocumentType
from audit.models import WordCell
from docx import Document, oxml
from PIL import Image


def submission_control(*, generic=False):
    properties = '<w:alias w:val="首次提交"/>'
    if not generic:
        properties += '<w14:checkbox><w14:checked w14:val="1"/></w14:checkbox>'
    return oxml.parse_xml(f"""<w:sdt xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
      xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml">
      <w:sdtPr>{properties}</w:sdtPr>
      <w:sdtContent><w:p><w:r><w:t>☒ 首次提交</w:t></w:r></w:p></w:sdtContent>
    </w:sdt>""")


def image_payload(size, color):
    image = Image.new("RGB", size, color=color)
    payload = BytesIO()
    image.save(payload, format="PNG")
    image.close()
    payload.seek(0)
    return payload


def psw_document(*, images=True, checkboxes=True, nested_submission=False, generic_submission=False, images_outside=False, merged_disposition=False, duplicate=False):
    document = Document()
    document.add_paragraph("DOCX PSW 测试表单")
    delivery = document.add_table(rows=3, cols=2)
    delivery.cell(0, 0).merge(delivery.cell(0, 1)).text = "生产件批准交付物文件清单"
    delivery.cell(1, 0).text = "项目"
    delivery.cell(1, 1).text = "附件"
    delivery.cell(2, 0).text = "尺寸报告"
    delivery.cell(2, 1).text = "尺寸报告.xlsx"
    main = document.add_table(rows=60, cols=6)
    main.cell(0, 0).merge(main.cell(0, 5)).text = "零件提交保证书 PSW"
    main.cell(1, 0).text = "供应商名称/供应商代码"
    main.cell(1, 3).text = "顾客名称"
    main.cell(2, 0).text = "示例总公司/S001"
    main.cell(2, 3).text = "理想汽车"
    fields = (
        (3, "重量(kg)", "1.2345"),
        (4, "零件名称", "扰流板"),
        (5, "理想汽车零件号", "L123"),
        (6, "供方料号", "S123"),
        (7, "图纸号", "D123"),
        (8, "模具穴号", "1"),
        (9, "工程更改版本", "A"),
        (10, "版本日期", "2026-08-01"),
        (11, "街道地址", "示例路1号"),
        (12, "城市", "上海"),
        (13, "省", "上海"),
        (14, "国家", "中国"),
        (15, "顾客名称", "理想汽车"),
        (16, "设计开发", "张三"),
        (17, "采购工程", "李四"),
        (18, "PTC", "王五"),
        (19, "经授权的供方代表签字", "赵六"),
    )
    for row, label, value in fields:
        main.cell(row, 0).text = label
        main.cell(row, 1).text = value
    main.cell(31, 0).text = "提交原因"
    if checkboxes:
        if nested_submission or generic_submission:
            nested = main.cell(32, 0).add_table(rows=1, cols=1)
            nested.cell(0, 0).paragraphs[0]._p.append(submission_control(generic=generic_submission))
        else:
            main.cell(32, 0).text = "☒ 首次提交"
    main.cell(44, 0).text = "认可情况"
    if merged_disposition:
        main.cell(44, 1).merge(main.cell(44, 3)).text = "☒ 批准 ☒ 条件批准 ☐ 拒绝" if checkboxes else "批准 条件批准 拒绝"
    else:
        for column, label in enumerate(("批准", "条件批准", "拒绝"), 1):
            mark = "☒" if column == 1 else "☐"
            main.cell(44, column).text = f"{mark} {label}" if checkboxes else label
    for row, label in enumerate(("尺寸测量", "外观标准", "材料和功能试验", "统计过程数据"), 49):
        main.cell(row, 0).text = f"☒ {label}" if checkboxes else label
    main.cell(54, 0).text = "这些结果均满足所有图纸和规范要求"
    main.cell(54, 1).text = "☒ 是" if checkboxes else "是"
    if images:
        for row, size, color in ((56, (48, 48), (220, 0, 0)), (57, (32, 40), (0, 0, 180))):
            paragraph = document.add_paragraph() if images_outside else main.cell(row, 4).paragraphs[0]
            paragraph.add_run().add_picture(image_payload(size, color))
    if duplicate:
        document.element.body.append(deepcopy(main._tbl))
    return document


class WordVisualRuntime:
    read_ocr_visual_facts = None

    def __init__(self):
        self.unexpected_calls = []

    def __getattr__(self, name):
        self.unexpected_calls.append(name)
        raise AssertionError(f"Native DOCX must not use external conversion or rendering: {name}")


@pytest.fixture(params=["li/L17", "nio/N17"])
def leaf(request):
    return request.param


@pytest.fixture
def psw_rules(leaf):
    customer, entry = leaf.split("/")
    published = leaf_rules({"li": "理想", "nio": "蔚来"}[customer], entry)
    return RuleInput(rule_id="confirmed-psw-rules", type=published["type"], rules=published["rules"])


@pytest.fixture
def audit(leaf, monkeypatch, run_checks, psw_rules):
    monkeypatch.setattr("documents.ai.run_json", lambda *args, **kwargs: pytest.fail("DOCX must not call the text model"))

    def check(path, runtime):
        with bind_runtime(runtime):
            results = run_checks(
                AuditInput(audit_id="psw-word", file_url=str(path)),
                psw_rules,
                leaf=leaf,
            )
        assert runtime.unexpected_calls == []
        return results

    return check


def test_native_word_fields_and_controls_remain_known_while_visuals_stay_unconfirmed(tmp_path, audit, leaf):
    path = tmp_path / "psw.docx"
    psw_document().save(path)
    runtime = WordVisualRuntime()

    results = audit(path, runtime)

    assert [result.status for result in results] == ["PASS", "PASS", "UNABLE", "PASS", "UNABLE", "PASS", "PASS", "PASS", "PASS", "PASS"]
    assert all(result.evidence is not None for result in results)
    assert results[0].evidence.used == "structure"
    assert results[0].evidence.source_format == "docx"
    assert results[2].evidence.used == "none"
    assert results[2].evidence.sources == ()
    gaps = {gap.point_id for gap in results[4].proof.proof_points()}
    if leaf == "li/L17":
        assert results[4].evidence.used == "structure"
        assert {source.excerpt for source in results[4].evidence.sources} == {"赵六"}
        assert gaps == {"psw:psw_stamp_present"}
    else:
        assert results[4].evidence.used == "none"
        assert gaps == {"psw:psw_stamp_present", "psw:authorized_signature_present"}


def test_missing_stamp_images_and_required_checkmarks_do_not_invent_passes(tmp_path, audit, leaf):
    path = tmp_path / "psw.docx"
    psw_document(images=False, checkboxes=False).save(path)
    runtime = WordVisualRuntime()

    results = audit(path, runtime)

    assert [results[index].status for index in (2, 4, 6, 7)] == ["NG", "NG", "NG", "NG"]
    assert results[2].evidence.used == "structure"
    defects = {defect.point_id for defect in results[4].proof.proof_points()}
    assert defects == ({"psw:psw_stamp_present"} if leaf == "li/L17" else {"psw:psw_stamp_present", "psw:authorized_signature_present"})


@pytest.mark.parametrize("control", ["nested-checkbox", "generic-checkbox-character"])
def test_nested_submission_controls_remain_authoritative(tmp_path, audit, control):
    path = tmp_path / "psw.docx"
    psw_document(nested_submission=control == "nested-checkbox", generic_submission=control == "generic-checkbox-character").save(path)

    results = audit(path, WordVisualRuntime())

    assert results[6].status == "PASS"


def test_embedded_images_outside_the_main_table_do_not_invent_seal_facts(tmp_path, audit):
    path = tmp_path / "psw.docx"
    psw_document(images_outside=True).save(path)
    runtime = WordVisualRuntime()

    results = audit(path, runtime)

    assert results[2].status == "UNABLE"
    assert results[4].status == "UNABLE"


def test_a_corrupt_embedded_image_package_is_an_execution_error(tmp_path, audit):
    path = tmp_path / "psw.docx"
    psw_document().save(path)
    with ZipFile(path) as archive:
        entries = [(item.filename, archive.read(item)) for item in archive.infolist()]
    image = next(payload for name, payload in entries if name.startswith("word/media/"))
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_STORED) as archive:
        for name, payload in entries:
            archive.writestr(name, payload)
    package = bytearray(buffer.getvalue())
    package[package.index(image)] ^= 1
    path.write_bytes(package)
    runtime = WordVisualRuntime()

    results = audit(path, runtime)

    assert [result.status for result in results] == ["ERR"] * 10


def test_merged_disposition_cell_preserves_multiple_selected_options(tmp_path, audit):
    path = tmp_path / "psw.docx"
    psw_document(merged_disposition=True).save(path)

    results = audit(path, WordVisualRuntime())

    assert results[7].status == "NG"
    (defect,) = results[7].proof.proof_points()
    assert [ref.locator for ref in defect.sources] == [WordCell(table=2, row=45, column=2)]
    assert "同时勾选批准、条件批准" in defect.observation


def test_filled_square_in_the_disposition_row_follows_the_customer_clause(tmp_path, audit, leaf):
    path = tmp_path / "psw.docx"
    document = psw_document(images=False)
    document.tables[1].cell(44, 1).text = "■ 批准"
    document.save(path)
    result = audit(path, WordVisualRuntime())[7]
    assert result.status == ("PASS" if leaf == "nio/N17" else "NG")


def test_unassigned_graphics_do_not_prove_bare_options_unchecked(tmp_path, audit):
    path = tmp_path / "psw.docx"
    psw_document(checkboxes=False, images=True).save(path)
    result = audit(path, WordVisualRuntime())[7]
    assert result.status == "UNABLE"


def test_ambiguous_primary_tables_do_not_send_arbitrary_images_to_visual_rules(tmp_path, audit):
    path = tmp_path / "psw.docx"
    psw_document(duplicate=True).save(path)
    runtime = WordVisualRuntime()

    results = audit(path, runtime)

    assert results[2].status == "UNABLE"
    assert results[4].status == "UNABLE"


def add_graphic_footnote(document):
    relationship_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    word_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    document.tables[1].cell(19, 1).paragraphs[0]._p.append(oxml.parse_xml(f'<w:r xmlns:w="{word_ns}"><w:footnoteReference w:id="1"/></w:r>'))
    packed = BytesIO()
    document.save(packed)
    with ZipFile(BytesIO(packed.getvalue())) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    relations = ET.fromstring(parts["word/_rels/document.xml.rels"])
    ET.SubElement(
        relations, f"{{{relationship_ns}}}Relationship", {"Id": "rIdFootnote", "Type": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes", "Target": "footnotes.xml"}
    )
    parts["word/_rels/document.xml.rels"] = ET.tostring(relations)
    types = ET.fromstring(parts["[Content_Types].xml"])
    ET.SubElement(
        types,
        "{http://schemas.openxmlformats.org/package/2006/content-types}Override",
        {"PartName": "/word/footnotes.xml", "ContentType": "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"},
    )
    parts["[Content_Types].xml"] = ET.tostring(types)
    parts["word/footnotes.xml"] = (
        f'<w:footnotes xmlns:w="{word_ns}" xmlns:v="urn:schemas-microsoft-com:vml" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<w:footnote w:id="1"><w:p><w:r><w:pict><v:shape style="width:40pt;height:40pt">'
        '<v:imagedata r:id="rIdSeal"/></v:shape></w:pict></w:r></w:p></w:footnote></w:footnotes>'
    ).encode()
    parts["word/_rels/footnotes.xml.rels"] = (
        f'<Relationships xmlns="{relationship_ns}"><Relationship Id="rIdSeal" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
        'Target="media/seal.png"/></Relationships>'
    ).encode()
    image = BytesIO()
    Image.new("RGB", (40, 40), "red").save(image, format="PNG")
    parts["word/media/seal.png"] = image.getvalue()
    result = BytesIO()
    with ZipFile(result, "w", ZIP_DEFLATED) as archive:
        for name, data in parts.items():
            archive.writestr(name, data)
    return result.getvalue()


@pytest.mark.parametrize("leaf", ["li/L17", "nio/N17"])
def test_unparsed_graphic_footnote_does_not_prove_an_absent_stamp(tmp_path, monkeypatch, run_checks, leaf, psw_rules):
    from documents.word import extract_docx_structure

    path = tmp_path / "footnote-seal.docx"
    content = add_graphic_footnote(psw_document(images=False, checkboxes=False))
    path.write_bytes(content)
    parsed = extract_docx_structure(content)
    assert parsed.valid and not parsed.visual_evidence
    for name in ("PPAP_MODEL_VISION_MODEL", "PPAP_MODEL_VISION_API_KEY", "PPAP_MODEL_VISION_BASE_URL"):
        monkeypatch.setenv(name, "")
    results = run_checks(
        AuditInput(audit_id="word-with-opaque-footnote", file_url=str(path)),
        psw_rules,
        leaf=leaf,
    )
    assert results[2].status == "UNABLE"
    assert results[4].status == "UNABLE"


@pytest.mark.parametrize("version", ["v2", "v3"])
def test_word_native_source_reads_bind_real_version_and_original_cell(tmp_path, version):
    import importlib

    from audit.models import WordParagraph
    from audit.standard_suites import predefined_directory_suites
    from audit.tools.carrier_proofs import PSW_DOCX_CONTRACT, open_carrier_workbook
    from documents.original import Original

    path = tmp_path / "psw.docx"
    psw_document().save(path)
    company, leaf = ("li", "L17") if version == "v2" else ("nio", "N17")
    suite = next(item for item in predefined_directory_suites() if item.source_path == f"{company}/{leaf}")
    module = importlib.import_module(f"audit.checkers.{company}.{leaf}.checker")
    doc = Original("frozen-word", path)
    for number in (1, 2, 4, 6, 7, 8, 9, 10):
        fn_name = suite.entrypoints[f"{leaf}:{number}"].split(":", 1)[1]
        result = getattr(module, fn_name)(doc)
        assert result.status == "PASS"
        assert result.checks_performed > 0
        assert result.evidence.sources
        for source in result.evidence.sources:
            locator = {**source.locator.model_dump(mode="json"), "file_version_id": source.file_version_id}
            assert locator["file_version_id"] == "frozen-word"
            assert locator["kind"] == "docx_cell"
            assert locator["table"] in {1, 2}
    with open_carrier_workbook(doc, doc_type=PpapDocumentType.PSW, docx_contract=PSW_DOCX_CONTRACT) as carrier:
        ops = carrier.docx_map
        assert ops is not None
        assert ops.source_locator("word/document.xml", "body/tbl[2]/tr[57]/tc[5]/p[1]/drawing[1]") == WordCell(table=2, row=57, column=5)
        assert ops.source_locator("word/document.xml", "body/p[1]/drawing[1]") == WordParagraph(paragraph=1)
        assert ops.source_locator("word/header1.xml", "body/p[1]") is None
        assert ops.source_locator("word/document.xml", "body/tbl[999]/tr[1]/tc[1]") is None
