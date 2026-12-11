"""Explicit checkbox glyphs need one source-located disposition row."""

from copy import deepcopy
from unittest.mock import Mock

import pytest
from audit.engine.checkers.psw_checkbox_evidence import read_disposition_facts
from audit.engine.checkers.psw_visual_evidence import prove_psw_observation
from audit.models import EvidenceSource, PdfPage
from audit.tools.audit_ir import Read

_SHA = "a" * 64


def row():
    # A minimal native text layer with the geometry of an authorized page-4 disposition row,
    # with no customer document content.
    return [
        {"index": 118, "text": "认可情况：", "pdf_bbox": [52.977749, 700.375183, 85.963898, 708.873657], "source": "native_pdf"},
        {"index": 119, "text": "□批准", "pdf_bbox": [109.953819, 699.375366, 137.442276, 709.873474], "source": "native_pdf"},
        {"index": 120, "text": "□条件批准", "pdf_bbox": [257.891693, 699.375366, 298.874481, 707.87384], "source": "native_pdf"},
        {"index": 122, "text": "□拒绝", "pdf_bbox": [398.832489, 698.875427, 425.821167, 709.373596], "source": "native_pdf"},
    ]


def read(texts, *, witness=None):
    return read_disposition_facts(texts, witness or Mock(), page=4, source_sha256=_SHA)


def prove(facts, witness):
    located = {}
    for call in witness.call_args_list:
        receipt, text = call.args
        field = receipt["fact"]
        source = EvidenceSource(file_version_id="warrant", kind="structure", locator=PdfPage(page=receipt["page"], region=tuple(receipt["bbox"])), excerpt=text)
        located[field] = Read(facts[field], source)
    return prove_psw_observation(8, located, rule_text="认可情况须恰好勾选一项。")


def test_explicit_empty_boxes_are_false_and_rule_eight_is_ng():
    witness = Mock()
    facts = read(row(), witness=witness)
    assert facts == {"disposition_visible": True, "approved_checked": False, "conditional_checked": False, "rejected_checked": False}
    assert prove(facts, witness).status == "NG"
    assert witness.call_count == 4
    for call in witness.call_args_list:
        locator = call.args[0]
        assert locator["page"] == 4
        assert locator["source_sha256"] == _SHA
        assert locator["coordinate_system"] == "pdf_points_unrotated"
        assert call.kwargs["visual"] is False


@pytest.mark.parametrize("mark", ["☑", "☒"])
def test_attached_checked_glyph_is_known_without_inferring_other_fields(mark):
    texts = row()
    texts[1]["text"] = mark + "批准"
    witness = Mock()
    facts = read(texts, witness=witness)
    assert facts["approved_checked"] is True
    # Approval alone does not prove the independent submission-result boxes.
    assert prove(facts, witness).status == "UNABLE"


def test_option_text_alone_and_an_unattached_mark_are_unknown():
    texts = row()
    texts[1]["text"] = "批准"
    texts.append({**texts[1], "index": 200, "text": "□", "pdf_bbox": [100, 699, 108, 708]})
    assert read(texts)["approved_checked"] is None


@pytest.mark.parametrize("change", ["another_section", "another_anchor", "duplicate_option", "conflicting_option", "duplicate_id"])
def test_ambiguous_or_unscoped_marks_do_not_establish_a_state(change):
    texts = row()
    if change == "another_section":
        texts[1]["pdf_bbox"] = [110, 620, 138, 630]
    elif change == "another_anchor":
        texts.append({**texts[0], "index": 201, "pdf_bbox": [50, 500, 85, 510]})
    elif change == "duplicate_id":
        texts.append(deepcopy(texts[1]))
    else:
        texts.append({**texts[1], "index": 201, "text": "□批准" if change == "duplicate_option" else "☑批准"})
    assert read(texts)["approved_checked"] is None


@pytest.mark.parametrize("bbox", [None, [0, 0, 0, 1], [0, -1, 1, 2], [0, 0, float("inf"), 1], [0, 0, 1], [0, 0, True, 1]])
def test_invalid_geometry_is_not_a_checkbox_fact(bbox):
    texts = row()
    texts[1]["pdf_bbox"] = bbox
    assert read(texts)["approved_checked"] is None


def test_no_anchor_or_missing_option_does_not_prove_absence():
    assert all(value is None for value in read(row()[1:]).values())
    assert read(row()[:2])["conditional_checked"] is None
    assert read([])["disposition_visible"] is None


def pdf_form(path, selection, result, *, raster_options=False, raster_result=False):
    import fitz

    with fitz.open() as document:
        page = document.new_page(width=600, height=800)
        lines = [
            (30, 50, "零件提交保证书"),
            (30, 90, "提交结果"),
            (30, 110, result + "尺寸测量"),
            (30, 130, "√外观标准"),
            (30, 150, "√材料和功能试验"),
            (30, 170, "√统计过程数据"),
            (30, 190, "这些结果均满足所有图纸和规范要求"),
            (300, 190, "√是"),
            (30, 210, "供方声明"),
            (30, 300, "认可情况"),
        ]
        for x, y, label in lines:
            if label.endswith("尺寸测量") and raster_result:
                with fitz.open() as raster:
                    row = raster.new_page(width=200, height=25)
                    row.insert_text((0, 15), label, fontname="china-s", fontsize=10)
                    page.insert_image(fitz.Rect(x, y - 15, x + 200, y + 10), stream=row.get_pixmap().tobytes("png"))
            else:
                page.insert_text((x, y), label, fontname="china-s", fontsize=10)
        options = [(160, "批准", selection), (280, "条件批准", "□"), (450, "拒绝", "□")]
        if raster_options:
            with fitz.open() as raster:
                original = raster.new_page(width=400, height=30)
                for x, label, mark in options:
                    original.insert_text((x - 150, 18), mark + label, fontname="china-s", fontsize=10)
                page.insert_image(fitz.Rect(150, 282, 550, 312), stream=original.get_pixmap().tobytes("png"))
        else:
            for x, label, mark in options:
                page.insert_text((x, 300), mark + label, fontname="china-s", fontsize=10)
        document.save(path)


@pytest.mark.parametrize(("selection", "result", "li", "nio"), [("√", "√", "PASS", "PASS"), ("■", "√", "NG", "PASS"), ("√", "■", "NG", "NG")])
def test_registered_warrants_read_native_marks_at_their_own_options(tmp_path, monkeypatch, selection, result, li, nio):
    from audit.checkers.li.L17.checker import clause_8
    from audit.checkers.nio.N17.checker import disposition_and_results_marked
    from documents.original import Original

    path = tmp_path / "warrant.pdf"
    pdf_form(path, selection, result)
    monkeypatch.setattr("audit.engine.checkers.psw_scope.observe_ocr_scopes", lambda *a, **kw: pytest.fail("all option shapes are visible in the original text"))
    doc = Original("frozen-warrant", path)
    for check, expected in ((clause_8, li), (disposition_and_results_marked, nio)):
        audited = check(doc)
        assert audited.status == expected
        if expected == "NG":
            (defect,) = audited.proof.proof_points()
            assert any("■" in source.excerpt for source in defect.sources)


@pytest.mark.parametrize(("mark", "expected_li"), [("checked", "PASS"), ("square", "NG"), (None, "UNABLE")])
def test_raster_positive_needs_the_permitted_shape_only_when_the_customer_distinguishes_it(tmp_path, monkeypatch, mark, expected_li):
    from audit.checkers.li.L17.checker import clause_8
    from audit.checkers.nio.N17.checker import disposition_and_results_marked
    from documents.original import Original

    path = tmp_path / "warrant.pdf"
    pdf_form(path, "√" if mark == "checked" else "■", "√", raster_options=True)
    calls = []

    def observe(images, fields, witness, **options):
        calls.append(tuple(fields))
        values = {}
        for field in fields:
            value = mark if field == "approved_checked_mark" else field == "approved_checked"
            values[field] = value
            if value is not None:
                witness({**images[0].locator, "fact": field, "observed_value": value}, str(value), visual=True)
        return {"pdf:1": values}

    monkeypatch.setattr("audit.engine.checkers.psw_scope.observe_ocr_scopes", observe)
    doc = Original("frozen-raster", path)
    assert clause_8(doc).status == expected_li
    assert ("approved_checked_mark",) in calls
    calls.clear()
    assert disposition_and_results_marked(doc).status == "PASS"
    assert not any(field.endswith("_mark") for call in calls for field in call)


def test_conditionally_approved_comment_below_the_label_follows_the_registered_rule(tmp_path, monkeypatch):
    import fitz
    from audit.checkers.li.L17.checker import clause_10
    from audit.checkers.nio.N17.checker import conditional_approval_comments_filled
    from documents.original import Original

    path = tmp_path / "comments.pdf"
    with fitz.open() as document:
        page = document.new_page()
        for x, y, text in [(30, 50, "零件提交保证书"), (30, 300, "认可情况"), (140, 300, "□批准"), (250, 300, "√条件批准"), (420, 300, "□拒绝"), (50, 340, "补充评论"), (50, 365, "需复测")]:
            page.insert_text((x, y), text, fontname="china-s")
        document.save(path)

    def observe(images, fields, witness, **kwargs):
        facts = {}
        with fitz.open(path) as original:
            for field, description in fields.items():
                region = fitz.Rect(105, 328, 430, 344)
                value: str | bool = ""
                if field == "comments_present":
                    if "下方" in description or "右侧" not in description:
                        region |= fitz.Rect(45, 347, 430, 370)
                    value = "需复测" in original[0].get_textbox(region)
                witness({**images[0].locator, "bbox": list(region), "fact": field, "observed_value": value}, str(value), visual=True)
                facts[field] = value
        return {"pdf:1": facts}

    monkeypatch.setattr("audit.engine.checkers.psw_scope.observe_ocr_scopes", observe)
    doc = Original("comment-position", path)
    assert clause_10(doc).status == "NG"
    assert conditional_approval_comments_filled(doc).status == "PASS"


@pytest.mark.parametrize(("shape", "expected"), [("square", "NG"), ("checked", "PASS"), (None, "UNABLE")])
def test_raster_submission_results_require_the_same_mark_for_either_customer(tmp_path, monkeypatch, shape, expected):
    from audit.checkers.li.L17.checker import clause_8
    from audit.checkers.nio.N17.checker import disposition_and_results_marked
    from documents.original import Original

    path = tmp_path / "result.pdf"
    pdf_form(path, "√", "√" if shape == "checked" else "■", raster_result=True)

    def observe(images, fields, witness, **kwargs):
        facts = {}
        for field in fields:
            assert field in {"dimensional_checked", "dimensional_checked_mark"}
            value = True if field == "dimensional_checked" else shape
            facts[field] = value
            if value is not None:
                witness({**images[0].locator, "fact": field, "observed_value": value}, str(value), visual=True)
        return {"pdf:1": facts}

    monkeypatch.setattr("audit.engine.checkers.psw_scope.observe_ocr_scopes", observe)
    doc = Original("submission-result", path)
    for check in (clause_8, disposition_and_results_marked):
        result = check(doc)
        assert result.status == expected
        if expected == "NG":
            (defect,) = result.proof.proof_points()
            assert defect.point_id.endswith("dimensional_checked")
            assert defect.sources[0].excerpt == "square"


def test_printed_square_does_not_replace_the_adjacent_pdf_checkbox(tmp_path):
    import fitz
    from audit.engine.checkers.visual_facts import _native_disposition_texts

    path = tmp_path / "widget.pdf"
    pdf_form(path, "■", "√")
    with fitz.open(path) as document:
        page = document[0]
        widget = fitz.Widget()
        widget.field_name = "approval"
        widget.field_type = fitz.PDF_WIDGET_TYPE_CHECKBOX
        widget.rect = fitz.Rect(148, 289, 158, 300)
        page.add_widget(widget)
        document.saveIncr()
    with fitz.open(path) as document:
        native = _native_disposition_texts(document[0])
        assert "■批准" not in [part["text"] for part in native]
        assert "□拒绝" in [part["text"] for part in native]
