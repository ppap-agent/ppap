"""Physical rows, PDF text lines, and Word body paragraphs of an original file."""

import zipfile
from pathlib import Path

import fitz


def pdf_page_text(path: str) -> list[str]:
    with fitz.open(path) as document:
        return [page.get_text() for page in document]


def page_scanned(page: fitz.Page) -> bool:
    """A blank page or an image covering at least four fifths of its area needs a visual read."""
    return not page.get_text().strip() or any(abs(fitz.Rect(image["bbox"]) & page.rect) >= 0.8 * abs(page.rect) for image in page.get_image_info())


def scanned_pages(path: str | Path) -> list[int]:
    if Path(path).suffix.lower() != ".pdf":
        return []
    with fitz.open(path) as document:
        return [page.number + 1 for page in document if page_scanned(page)]


def unread_text_reason(path: str | Path) -> str | None:
    """Describe the physical content outside a text search, or None for complete coverage."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        with fitz.open(path) as document:
            blank_pages = [str(page.number + 1) for page in document if not page.get_text().strip()]
            pictured = [str(page.number + 1) for page in document if page.get_images()]
        if blank_pages:
            return f"原件第{'、'.join(blank_pages)}页没有文字层"
        if pictured:
            return f"原件第{'、'.join(pictured)}页含图片"
    if suffix == ".xls":
        return "xls原件中的图片和文本框未能读取"
    if suffix in {".xlsx", ".xlsm"}:
        with zipfile.ZipFile(path) as archive:
            if any(name.startswith(("xl/drawings/", "xl/media/")) for name in archive.namelist()):
                return "原件含图片或文本框，其中的文字未能读取"
    return None


def has_word_headers_or_media(path: str | Path) -> bool:
    with zipfile.ZipFile(path) as archive:
        return any(name.startswith(("word/header", "word/footer", "word/media/")) for name in archive.namelist())
