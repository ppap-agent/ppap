"""Photo-only scope can decode pixels without declaring part correctness."""

from io import BytesIO

import fitz
import pytest
from documents.photo_inputs import validate_photo_input
from PIL import Image


def photo(format="PNG"):
    output = BytesIO()
    Image.new("RGB", (16, 12), "white").save(output, format=format)
    return output.getvalue()


@pytest.mark.parametrize(("filename", "format"), [("part.png", "PNG"), ("part.jpg", "JPEG"), ("part.jpeg", "JPEG"), ("part.webp", "WEBP")])
def test_actual_pixels_are_valid_without_a_content_judgment(filename, format):
    assert validate_photo_input(filename, photo(format)) == {"state": "valid", "reasons": [], "image_count": 1}


@pytest.mark.parametrize(
    ("filename", "content"),
    [("part.png", b"damaged"), ("part.png", photo("JPEG")), ("part.pdf", b"damaged"), ("part.svg", b"<svg/>"), ("photos.zip", b"PK")],
    ids=["damaged-image", "wrong-carrier", "damaged-pdf", "svg", "zip"],
)
def test_invalid_or_disguised_carriers_cannot_be_declared_readable(filename, content):
    assert validate_photo_input(filename, content)["state"] == "invalid"


def test_image_only_pdf_is_readable_but_text_only_pdf_is_not_photo_input():
    with fitz.open() as document:
        document.new_page().insert_image(fitz.Rect(0, 0, 100, 100), stream=photo())
        result = validate_photo_input("photos.pdf", document.tobytes())
        assert result == {"state": "valid", "reasons": [], "image_count": 1}
    with fitz.open() as document:
        document.new_page().insert_text((30, 30), "No photograph is present")
        assert validate_photo_input("text.pdf", document.tobytes())["state"] == "invalid"


def test_budget_exhaustion_is_unknown_technical_state(monkeypatch):
    monkeypatch.setattr("documents.photo_inputs._MAX_IMAGE_PIXELS", 10)
    assert validate_photo_input("part.png", photo())["state"] == "error"


@pytest.mark.parametrize(("filename", "format"), [("sample.BMP", "BMP"), ("sample.tif", "TIFF"), ("sample.TIFF", "TIFF")])
def test_original_sample_formats_are_decoded(filename, format):
    assert validate_photo_input(filename, photo(format))["state"] == "valid"


def test_multiframe_input_cannot_pass_as_one_sample():
    stream = BytesIO()
    image = Image.new("RGB", (20, 20))
    image.save(stream, format="TIFF", save_all=True, append_images=[image])
    assert validate_photo_input("sample.tiff", stream.getvalue())["state"] == "invalid"


@pytest.mark.parametrize(
    ("name", "maximum", "label", "value"),
    [
        ("_MAX_SOURCE_BYTES", len(photo()), "原件大小", f"{len(photo())} 字节"),
        ("_MAX_IMAGE_BYTES", len(photo()), "单图大小", f"{len(photo())} 字节"),
        ("_MAX_DIMENSION", 16, "单边长度", "16 像素"),
        ("_MAX_IMAGE_PIXELS", 192, "单图像素", "192 像素"),
    ],
)
def test_photo_budget_allows_exact_boundary_and_explains_the_measurement(monkeypatch, name, maximum, label, value):
    monkeypatch.setattr("documents.photo_inputs." + name, maximum)
    assert validate_photo_input("part.png", photo())["state"] == "valid"
    monkeypatch.setattr("documents.photo_inputs." + name, maximum - 1)
    result = validate_photo_input("part.png", photo())
    assert result["state"] == "error"
    assert all(term in result["reasons"][0] for term in (label, value, str(maximum - 1), "上限", "请"))


@pytest.mark.parametrize(("name", "maximum", "label", "value"), [("_MAX_TOTAL_PIXELS", 384, "累计像素", "384 像素"), ("_MAX_IMAGES", 2, "内嵌图片数", "2 张")])
def test_early_stop_is_a_lower_bound(monkeypatch, name, maximum, label, value):
    with fitz.open() as document:
        page = document.new_page()
        page.insert_image(fitz.Rect(0, 0, 160, 120), stream=photo())
        page.insert_image(fitz.Rect(0, 150, 160, 270), stream=photo("JPEG"))
        content = document.tobytes()
    monkeypatch.setattr("documents.photo_inputs." + name, maximum)
    assert validate_photo_input("part.pdf", content)["state"] == "valid"
    monkeypatch.setattr("documents.photo_inputs." + name, maximum - 1)
    result = validate_photo_input("part.pdf", content)
    assert result["state"] == "error"
    assert all(term in result["reasons"][0] for term in (label, value, "至少", str(maximum - 1), "上限", "请"))


def test_a_long_document_mistaken_for_a_photo_names_the_exact_limit_and_recovery():
    with fitz.open() as document:
        for _ in range(384):
            document.new_page()
        result = validate_photo_input("part.pdf", document.tobytes())
    assert result["state"] == "error"
    assert all(term in result["reasons"][0] for term in ("384 页", "256 页", "普通文档"))


def test_encryption_and_temporary_read_failures_are_distinct(monkeypatch):
    with fitz.open() as document:
        document.new_page()
        data = document.tobytes(encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="owner", user_pw="password")
    encrypted = validate_photo_input("sample.pdf", data)
    assert encrypted["state"] == "invalid" and "加密" in encrypted["reasons"][0]

    def interrupted(*args, **kwargs):
        raise OSError("private")

    monkeypatch.setattr(fitz, "open", interrupted)
    result = validate_photo_input("sample.pdf", data)
    assert result["state"] == "error" and "重试" in result["reasons"][0] and "private" not in str(result)
