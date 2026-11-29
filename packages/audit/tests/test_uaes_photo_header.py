"""PHOTO:1 follows the encoded file type and cites the bytes that establish it."""

import json

import pytest
from audit.checkers.uaes.U13.checker import photo_format
from PIL import Image


@pytest.mark.parametrize(("suffix", "encoding", "source_format"), [(".gif", "JPEG", "jpg"), (".bmp", "PNG", "png"), (".bmp", "BMP", "bmp"), (".tiff", "TIFF", "tiff")])
def test_image_header_controls_format_and_evidence(tmp_path, suffix, encoding, source_format):
    path = tmp_path / ("原始照片" + suffix)
    Image.new("RGB", (2, 2)).save(path, format=encoding)
    result = photo_format(path)
    assert (result.status, result.evidence.source_format, result.checks_performed) == ("PASS", source_format, 1)
    assert encoding in result.suggestions
    (source,) = result.evidence.sources
    assert json.loads(source.locator) == {"kind": "file_version", "bytes": "0-15", "file_version_id": path.name}
    assert path.read_bytes()[:8].hex(" ") in source.excerpt


def test_native_gif_named_jpeg_fails_the_clause(tmp_path):
    path = tmp_path / "照片.jpg"
    Image.new("RGB", (2, 2)).save(path, format="GIF")
    result = photo_format(path)
    assert result.status == "NG" and "GIF" in result.suggestions
    assert result.evidence.source_format == "gif"


@pytest.mark.parametrize("data", [b"", b"B", b"abc", b"123456"], ids=["empty", "one-byte", "three-bytes", "six-bytes"])
def test_incomplete_or_unrecognised_header_cites_only_existing_bytes(tmp_path, data):
    path = tmp_path / "照片.tiff"
    path.write_bytes(data)
    result = photo_format(path)
    assert result.status == "NG"
    (source,) = result.evidence.sources
    expected = {"kind": "file_version", "file_version_id": path.name}
    if data:
        expected["bytes"] = f"0-{len(data) - 1}"
    assert json.loads(source.locator) == expected
    assert (data.hex(" ") if data else "0 字节") in source.excerpt


def test_unreadable_photo_is_distinct_from_an_observed_empty_file(tmp_path):
    item = photo_format(tmp_path / "missing.jpg")
    assert (item.status, item.checks_performed, item.evidence) == ("ERR", None, None)
    assert "PHOTO:1" in item.suggestions and str(tmp_path) not in item.suggestions
