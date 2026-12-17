"""A failed image-model request is reported as a failed model request, never as an unreadable original."""

import pytest
from audit.checker_lib.uaes.visual import transcribe_field
from audit.engine.rule_engine.context import ReadAbort
from audit.engine.rule_engine.contracts import Decision
from audit.engine.runtime import bind_runtime
from audit.models import PdfPage
from documents.ai import AIError


class _Runtime:
    def __init__(self, failure: Exception) -> None:
        self.failure = failure

    def read_ocr_visual_facts(self, **_request):
        raise self.failure


@pytest.mark.parametrize("code", ["timeout", "invalid_output", "provider_status"])
def test_failed_model_answer_is_a_failed_model_request(code):
    with bind_runtime(_Runtime(AIError(code))), pytest.raises(ReadAbort) as stop:  # type: ignore[arg-type]
        transcribe_field(b"png", "prompt", {"type": "object"}, "尺寸图片", location=PdfPage(page=1))
    assert stop.value.decision == Decision.ERR
    assert "模型请求失败" in stop.value.message


def test_other_read_failure_stays_an_unreadable_original():
    with bind_runtime(_Runtime(ValueError("broken image"))), pytest.raises(ReadAbort) as stop:  # type: ignore[arg-type]
        transcribe_field(b"png", "prompt", {"type": "object"}, "尺寸图片", location=PdfPage(page=1))
    assert stop.value.decision == Decision.ERR
    assert "原件读取失败" in stop.value.message


def test_warrant_recovers_the_embedded_picture_observation(monkeypatch) -> None:
    from audit.checker_lib.uaes.resources.warrant import _EMBEDDED_CORRECTION, EMBEDDED_READ, EmbeddedMarks

    prompts: list[str] = []
    actual = {"seal": True, "seal_text": "生产专用章", "handwriting": False, "detail": "圆形盖章印迹"}

    def provider(*, images, prompt, response_schema):
        assert images == [b"embedded picture"]
        prompts.append(prompt)
        return {**actual, "seal": "false"} if len(prompts) == 1 else actual

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", provider)
    result = transcribe_field(b"embedded picture", EMBEDDED_READ, EmbeddedMarks, "零件提交保证书上的图片", location=PdfPage(page=1), output_correction=_EMBEDDED_CORRECTION)
    assert result.model_dump() == actual
    assert prompts == [EMBEDDED_READ, EMBEDDED_READ + "\n" + _EMBEDDED_CORRECTION]


@pytest.mark.parametrize("change", ["wrong_value", "verdict", "omitted"])
def test_untrusted_ocr_cannot_replace_the_requested_facts(monkeypatch, change):
    from audit.checker_lib.uaes.resources.warrant import EMBEDDED_READ, EmbeddedMarks

    answer = {"seal": False, "seal_text": None, "handwriting": False, "detail": "未见盖章"}
    if change == "verdict":
        answer["verdict"] = "PASS"
    elif change == "wrong_value":
        answer["seal"] = "false"
    else:
        del answer["handwriting"]
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **_: answer)
    with pytest.raises(ReadAbort) as stop:
        transcribe_field(b"picture", EMBEDDED_READ, EmbeddedMarks, "保证书", location=PdfPage(page=1))
    assert stop.value.decision == Decision.ERR


def test_warrant_seal_after_six_unrelated_images(tmp_path, monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace

    from audit.checker_lib.uaes.warrant import _PICTURE, WarrantFacts, _Drawing, _Shape
    from audit.contracts import AuditInput, GroupContextInput
    from documents.original import Original
    from PIL import Image

    path = tmp_path / "marks.xls"
    audit = AuditInput(audit_id="form", file_url=str(path))
    facts = WarrantFacts(Original("form", path), GroupContextInput(by_audit_id={"form": audit}))
    shapes = []
    for row in range(1, 8):
        output = BytesIO()
        Image.new("RGB", (20, 20), (row, 0, 0)).save(output, format="PNG")
        shapes.append(_Shape(_PICTURE, (row, 1, row, 2), picture=output.getvalue()))
    facts._sheet = SimpleNamespace(
        sheet=SimpleNamespace(name="PSW"),
        book=SimpleNamespace(sheet_names=lambda: ["PSW", "附件"]),
        extents={"PSW": (7, 2), "附件": (7, 2)},
        drawing=_Drawing(shapes[:6]),
        shapes=shapes[:6],
    )
    monkeypatch.setattr("audit.checker_lib.uaes.warrant.sheet_shapes", lambda path, name: _Drawing(shapes[6:]))
    monkeypatch.setattr(facts, "transcription", lambda: {})

    def observe(*, images, **_):
        with Image.open(BytesIO(images[0])) as image:
            seal = image.getpixel((0, 0))[0] == 7
        return {"seal": seal, "seal_text": "示例公司" if seal else None, "handwriting": False, "detail": "红章" if seal else "图标"}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", observe)
    assert facts.seal() is True
    assert facts.reads.sources[-1].locator.sheet == "附件"
    assert facts.reads.sources[-1].locator.start == "A7"


def test_reused_pdf_picture_keeps_the_dimension_at_each_placement(tmp_path, monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace

    import fitz
    from audit.checker_lib.uaes.evidence import OriginalReads
    from audit.checker_lib.uaes.fmea import Rows
    from audit.clause_execution import ClauseExecution, active_clause
    from audit.contracts import AuditInput, GroupContextInput
    from documents.original import Original
    from PIL import Image

    path = tmp_path / "list.pdf"
    image = BytesIO()
    Image.new("RGB", (90, 30), "white").save(image, format="PNG")
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((160, 40), "特殊特性符号", fontname="china-s")
        for y in (100, 200, 300, 400):
            page.insert_text((170, y + 4), "SC")
        for y, number in [(100, "10"), (200, "20"), (300, "10")]:
            page.insert_image(fitz.Rect(55, y - 15, 145, y + 15), stream=image.getvalue())
            page.insert_text((80, y + 4), number, color=(1, 0, 0) if number == "20" else (0, 0, 0))
        pdf.save(path)

    def observe(*, images, **_):
        with Image.open(BytesIO(images[0])) as crop:
            red = crop.getchannel("R").getextrema()[0] > 200
        return dict(readable=True, name="", diameter=False, nominal="20" if red else "10", lower=None, upper=None, envelope=False, frame=None)

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", observe)
    target = AuditInput(audit_id="list", file_url=str(path))
    doc = Original("study", tmp_path / "study.xlsx")
    study = AuditInput(audit_id="study", file_url=str(doc.path))
    rows = Rows(doc, GroupContextInput(by_audit_id={"list": target, "study": study}), SimpleNamespace(scope=None, reads=OriginalReads(doc)))
    run = ClauseExecution("MSA:6", None, "study")
    token = active_clause.set(run)
    try:
        features, unpictured = rows.drawn_list_rows(target)
    finally:
        active_clause.reset(token)
    (missing,) = unpictured
    assert missing.file_version_id == "list" and missing.excerpt == "SC" and missing.locator.region[1] > 350
    assert [row.dimension for row in features] == ["10", "20", "10"]
    frames = [frame for reading in run.image_readings for frame in reading.frames]
    for frame, row in zip(frames, features, strict=True):
        (image,) = (s for s in row.sources if s.kind == "visual")
        (symbol,) = (s for s in row.sources if s.kind == "structure")
        assert frame.file_version_id == image.file_version_id == symbol.file_version_id == "list"
        assert frame.locator == image.locator
        assert symbol.excerpt == "SC" and symbol.locator != image.locator
    assert len({frame.locator for frame in frames}) == 3


def test_warrant_region_only_accepts_located_fields_missing_from_native_text(monkeypatch):
    from audit.checker_lib.uaes.resources.warrant import PARTS, WEIGHT, part_request

    identity = PARTS[0]
    native = {key: "already read" for key, _ in identity if key != WEIGHT[0]}
    prompt, schema = part_request(identity, native)
    assert schema["required"] == [WEIGHT[0]]
    fact = {"present": True, "value": "1.20 kg", "precision_as_written": "0.00", "bbox": [20, 90, 110, 150]}
    answer = {WEIGHT[0]: fact}
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **_: answer)
    assert transcribe_field(b"warrant", prompt, schema, "保证书正文", location=PdfPage(page=1)) == answer
    del fact["bbox"]
    with pytest.raises(ReadAbort) as error:
        transcribe_field(b"warrant", prompt, schema, "保证书正文", location=PdfPage(page=1))
    assert error.value.decision == Decision.ERR


def test_located_image_reading_cannot_move_to_another_original_page_or_region(monkeypatch):
    from audit.checker_lib.uaes.resources.warrant import EmbeddedMarks
    from audit.clause_execution import ClauseExecution, FrozenObservations, active_clause
    from audit.tools.visual import VisualFactsUnavailable, transcribe, visual_frame

    observed = {"seal": True, "seal_text": "生产专用章", "handwriting": False, "detail": "圆形印迹"}
    calls = []

    def answer(**kwargs):
        calls.append(1)
        return observed

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", answer)

    def read(version, page, x):
        frame = visual_frame(PdfPage(page=page, region=(x, 10, x + 20, 30)), version=version)
        return transcribe([b"cropped"], "只看指定栏", EmbeddedMarks, frames=(frame,))

    run = ClauseExecution("PSW:1", None, "submission")
    token = active_clause.set(run)
    try:
        actual = read("submission", 1, 10)
    finally:
        active_clause.reset(token)
    frozen = FrozenObservations((), tuple(run.image_readings))
    for version, page, x in [("submission", 1, 10), ("another", 1, 10), ("submission", 2, 10), ("submission", 1, 40)]:
        token = active_clause.set(ClauseExecution("PSW:1", None, "submission", frozen))
        try:
            if (version, page, x) == ("submission", 1, 10):
                assert read(version, page, x) == actual
            else:
                with pytest.raises(VisualFactsUnavailable):
                    read(version, page, x)
        finally:
            active_clause.reset(token)
    assert len(calls) == 1
