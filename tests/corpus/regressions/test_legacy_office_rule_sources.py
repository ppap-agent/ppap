"""Real binary Office rule originals are read by the offline rulebook reader."""

from io import BytesIO
from pathlib import Path

import olefile
import pytest
from documents.extractors import ExtractionError, get_extractor
from documents.office_conversion import convert_office
from pptx import Presentation
from pptx.util import Inches
from product.rulebook_import import original_text


def test_binary_word_reaches_offline_rulebook_reader():
    path = Path(__file__).resolve().parents[1] / "fixtures" / "legacy_doc" / "psw.doc"
    content = path.read_bytes()
    text = original_text(path)
    assert len(text.split()) > 1
    assert path.read_bytes() == content


def test_binary_presentation_reads_like_its_modern_original(tmp_path):
    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[6])
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(1)).text = "Retain the acceptance evidence."
    slide.shapes.add_table(1, 1, Inches(1), Inches(2), Inches(4), Inches(1)).table.cell(0, 0).text = "Record the serial number."
    opened = BytesIO()
    deck.save(opened)
    modern = opened.getvalue()
    binary = convert_office(modern, source_suffix="pptx", target_suffix="ppt", output_filter="ppt:MS PowerPoint 97", label="PowerPoint")
    with olefile.OleFileIO(BytesIO(binary)) as original:
        assert original.exists("PowerPoint Document")

    path = tmp_path / "Rules.PPT"
    path.write_bytes(binary)
    native = tmp_path / "Rules.pptx"
    native.write_bytes(modern)
    offline_text = original_text(path)
    native_text = original_text(native)
    for sentence in ("Retain the acceptance evidence.", "Record the serial number."):
        assert sentence in offline_text
        assert sentence in native_text
    assert path.read_bytes() == binary


@pytest.mark.parametrize("suffix", [".doc", ".ppt"])
def test_claimed_legacy_format_without_ole_is_rejected(suffix):
    with pytest.raises(ExtractionError, match="不是"):
        get_extractor(suffix).extract_text(b"not an Office file", file_path="rules" + suffix)
