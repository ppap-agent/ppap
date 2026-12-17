"""Only an affirmative, located imprint is a native positive; a printed hint is not an imprint."""

import struct
from base64 import b64decode
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from audit.checkers.uaes.U16.checker import require_imprint
from audit.engine.checkers.ocr_visual_facts import note_unreadable
from openpyxl import Workbook
from openpyxl.drawing.image import Image


def emf(caption, frame, ink, text_options):
    def record(kind, payload):
        payload += b"\0" * (-len(payload) % 4)
        return struct.pack("<II", kind, 8 + len(payload)) + payload

    text = caption.encode("utf-16-le")
    run = bytearray(68)
    struct.pack_into("<iiII", run, 28, 10, 10, len(text) // 2, 76)
    struct.pack_into("<I", run, 44, text_options)  # ETO_CLIPPED with an empty rectangle paints no glyphs
    if frame:
        x, y, u, v = frame
        corners = [(x, y), (u, y), (u, v), (x, v), (x, y)]
        outline = record(87, struct.pack("<iiiiI", *frame, 5) + b"".join(struct.pack("<hh", *p) for p in corners))
    else:
        outline = b""
    body = b"".join(
        [
            record(38, struct.pack("<IIiiI", 1, 0, 1, 0, ink)),
            record(37, struct.pack("<I", 1)),
            record(24, struct.pack("<I", ink)),
            record(84, run + text),
            outline,
            record(14, b"\0" * 12),
        ]
    )

    header = bytearray(80)
    struct.pack_into("<8i", header, 0, 0, 0, 50, 50, 0, 0, 1250, 1250)
    header[32:36] = b" EMF"
    struct.pack_into("<I", header, 40, 88 + len(body))
    return record(1, header) + body


def workbook(path, caption, frame, ink=0xFF0000, text_options=0, *, other=None, cropped=False):
    png = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLbtAAAAABJRU5ErkJggg==")
    base = BytesIO()
    book = Workbook()
    book.active["A1"] = "过程流程图"
    book.active.add_image(Image(BytesIO(png)), "C3")
    if other:
        book.active["E5"] = "下一工序"
        book.active.add_image(Image(BytesIO(png)), other)
    book.save(base)
    book.close()
    with ZipFile(base) as original, ZipFile(path, "w", ZIP_DEFLATED) as out:
        for member in original.namelist():
            raw = original.read(member)
            if member.endswith("image1.png"):
                member, raw = "xl/media/image1.emf", emf(caption, frame, ink, text_options)
            elif cropped and member == "xl/drawings/drawing1.xml":
                raw = raw.replace(b"<a:stretch", b'<a:srcRect xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" l="50000"/><a:stretch', 1)
            elif member.endswith(".rels"):
                raw = raw.replace(b"image1.png", b"image1.emf")
            elif member == "[Content_Types].xml":
                raw = raw.replace(b"</Types>", b'<Default Extension="emf" ContentType="image/x-emf"/></Types>')
            out.writestr(member, raw)


@pytest.mark.parametrize(
    ("caption", "other", "cropped", "known"),
    [
        ("受 控", "D4", False, True),
        ("controlled", "D4", False, True),
        ("受控尺寸", "D4", False, False),
        ("受控", "D4", True, False),
        ("受控", "C3", False, False),
    ],
)
def test_only_a_complete_imprint_can_be_excluded_from_a_feature_search(tmp_path, caption, other, cropped, known):
    from audit.checker_lib.uaes.diagnostic_sites import checked_text_range
    from audit.checker_lib.uaes.evidence import OriginalReads
    from audit.checker_lib.uaes.tables import TableFacts
    from audit.engine.rule_engine import RuleContext, Sheet
    from documents.original import Original
    from documents.pdf import PdfSpec
    from openpyxl import load_workbook

    path = tmp_path / "plan.xlsx"
    workbook(path, caption, (0, 0, 20, 20), other=other, cropped=cropped)
    doc = Original("plan", path)
    book = load_workbook(path)
    scope = RuleContext(None, book, file_version_id="plan")
    facts = TableFacts(scope, OriginalReads(doc), "", None, {"plan": (doc, PdfSpec())})
    sheet = Sheet(scope, book.active)
    assert checked_text_range(facts, sheet, 3, 3, 3, 3) is None
    assert checked_text_range(facts, sheet, 3, 3, 4, 4, purpose="feature_search") is None
    assert (checked_text_range(facts, sheet, 3, 3, 3, 3, purpose="feature_search") is not None) == known
    if known:
        (stamp,) = (s for s in facts.reads.sources if s.kind == "visual")
        assert stamp.file_version_id == "plan" and stamp.locator.start == "C3" and stamp.excerpt == caption
    book.close()


@pytest.mark.parametrize(
    ("caption", "frame", "observed", "unreadable", "status", "calls"),
    [
        ("Controlled", (0, 0, 20, 20), None, False, "PASS", 0),
        ("非受控", (0, 0, 20, 20), False, False, "NG", 1),
        ("受控章盖章处", (0, 0, 20, 20), None, False, "UNABLE", 1),
        ("受控：", (0, 0, 20, 20), False, False, "NG", 1),
        ("受控", None, None, False, "UNABLE", 1),
        ("受控", (30, 30, 50, 50), None, False, "UNABLE", 1),
        ("?", None, None, True, "NG", 2),
        ("?", None, None, None, "UNABLE", 2),
    ],
)
def test_flow_chart_checks_the_actual_imprint(tmp_path, monkeypatch, caption, frame, observed, unreadable, status, calls):
    path = tmp_path / "flow.xlsx"
    workbook(path, caption, frame)
    observed_fields = []

    def visual(item, fields, witness, **_):
        observed_fields.extend(fields)
        if unreadable is not False and "controlled_stamp" in fields:
            note_unreadable(fields)
        observed_fields_map = {key: observed if key == "controlled_stamp" else unreadable for key in fields}
        for key, value in observed_fields_map.items():
            witness({"kind": "xlsx_cell", "sheet": "Sheet", "cell": "C3", "fact": key, "observed_value": value, "coverage": "complete" if value is not None else "unreadable"}, caption, visual=True)
        return observed_fields_map

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", visual)
    result = require_imprint(path)
    assert result.status == result.proof.status == status, result.suggestions
    assert len(observed_fields) == calls
    if unreadable:
        assert "人工复核" in result.suggestions


@pytest.mark.parametrize(("ink", "text_options"), [(0, 0), (0xFF0000, 4)])
def test_printed_caption_or_clipped_glyphs_do_not_prove_an_imprint(tmp_path, monkeypatch, ink, text_options):
    path = tmp_path / "flow.xlsx"
    workbook(path, "受控", (0, 0, 20, 20), ink=ink, text_options=text_options)
    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", lambda *args, **kwargs: {"controlled_stamp": None})
    assert require_imprint(path).status == "UNABLE"
