"""Filename admission only. The validation worker still checks the actual bytes."""

from pathlib import Path

DOCUMENT_SUFFIXES = frozenset({".xlsx", ".xls", ".xlsm", ".docx", ".doc", ".pdf"})
# Comparison drawings use the existing single-image formats. UAES sample photos also accept BMP and TIFF originals.
PICTURE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})
PICTURE_FORMATS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP", ".bmp": "BMP", ".tif": "TIFF", ".tiff": "TIFF"}
PHOTO_SUFFIXES = frozenset(PICTURE_FORMATS) | {".pdf"}
ARCHIVE_SUFFIXES = frozenset({".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".tgz"})


def supports_filename(name: str, *, photo: bool = False) -> bool:
    return Path(name).suffix.casefold() in (PHOTO_SUFFIXES if photo else DOCUMENT_SUFFIXES)


def archive_filename(name: str) -> bool:
    return Path(name).suffix.casefold() in ARCHIVE_SUFFIXES
