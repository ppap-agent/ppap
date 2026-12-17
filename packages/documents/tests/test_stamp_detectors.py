"""Only visible pixels of report pictures contribute to the stamp signal."""

from io import BytesIO

import pytest
from documents.images.detectors import detect_seal
from PIL import Image, ImageDraw


@pytest.mark.parametrize(("alpha", "expected"), [(255, True), (0, False)])
def test_only_a_visible_stamp_counts(alpha, expected):
    image = Image.new("RGBA", (300, 300), "white")
    ImageDraw.Draw(image).ellipse((100, 100, 230, 230), outline=(220, 0, 0, alpha), width=18)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    assert detect_seal(buffer.getvalue()) is expected


def test_invalid_picture_cannot_prove_no_stamp():
    with pytest.raises(OSError):
        detect_seal(b"not an image")
