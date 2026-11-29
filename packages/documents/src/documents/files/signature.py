"""Observe file signatures and count embedded image objects without decoding them."""

from __future__ import annotations

import zipfile
from io import BytesIO

import fitz

_SIGNATURES = (
    (b"\xff\xd8\xff", "JPEG"),
    (b"\x89PNG\r\n\x1a\n", "PNG"),
    (b"BM", "BMP"),
    (b"II*\x00", "TIFF"),
    (b"MM\x00*", "TIFF"),
    (b"%PDF", "PDF"),
    (b"PK\x03\x04", "ZIP"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "OLE"),
    (b"GIF8", "GIF"),
)
_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".gif", ".emf", ".wmf", ".webp")


def signature(head: bytes) -> str | None:
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "WebP"
    return next((name for magic, name in _SIGNATURES if head.startswith(magic)), None)


def embedded_image_count(content: bytes, container: str | None) -> int | None:
    """Count distinct PDF image objects or packaged media. None means the count is unknown."""
    try:
        if container == "PDF":
            with fitz.open(stream=content, filetype="pdf") as document:
                return len({image[0] for page in document for image in page.get_images(full=True)})
        if container == "ZIP":
            with zipfile.ZipFile(BytesIO(content)) as archive:
                return sum(1 for name in archive.namelist() if "/media/" in name and name.lower().endswith(_IMAGE_SUFFIXES))
    except (RuntimeError, ValueError, zipfile.BadZipFile, OSError):
        return None
    return None
