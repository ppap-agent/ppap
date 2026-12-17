"""Physical rows, PDF text lines, and Word body paragraphs of an original file."""

import re
import zipfile
from collections.abc import Iterator
from pathlib import Path

import fitz

from documents.excel import load_excel_workbook
from documents.excel.visual import sheet_rich_cells
from documents.files.printed import printed_lines, printed_text


def _sheet_values(path: str, sheet):
    placeholders = None
    for row in sheet.iter_rows():
        values = []
        for cell in row:
            value = cell.value
            if cell.data_type == "e" and Path(path).suffix.lower() in {".xlsx", ".xlsm"}:
                if placeholders is None:
                    placeholders = {mark.placeholder for mark in sheet_rich_cells(path, sheet.title) if mark.placeholder}
                if cell.coordinate in placeholders:
                    value = None
            values.append(value)
        yield values


def worksheet_rows(path: str) -> Iterator[tuple[str, Iterator[tuple[str, ...]]]]:
    """Yield every worksheet, including empty sheets. Consume its rows before advancing."""
    book = load_excel_workbook(path)
    try:
        for sheet in book.worksheets:
            rows = (tuple("" if value is None else str(value).strip() for value in row) for row in _sheet_values(path, sheet))
            yield sheet.title, rows
    finally:
        book.close()


def pdf_page_text(path: str) -> list[str]:
    with fitz.open(path) as document:
        return [printed_text(page) for page in document]


def page_scanned(page: fitz.Page, *, text: str | None = None) -> bool:
    """A page number or watermark over a scan is not a usable text layer."""
    if text is not None and not text.strip():
        return True
    # Image boxes are reported before page rotation. Include scans stored as adjacent strips.
    bounds = page.rect * page.derotation_matrix
    area = abs(bounds)
    if not area:
        return False
    placements = {fitz.Rect(image["bbox"]) & bounds for image in page.get_image_info()}
    coverage = sum(abs(rect) for rect in placements) / area
    if bounds in placements:
        return True
    if coverage < 0.25:
        return text is None and not any(line.strip() for line, _, _ in printed_lines(page))

    # Scans fitted inside margins can occupy less than half the sheet. A separate
    # caption in the body is native content, unlike a watermark over the image
    # or a page number in the header/footer.
    margin = bounds.height * 0.1
    side = bounds.width * 0.1
    marks = set()
    characters = 0
    separate = False
    for label, box, translucent in printed_lines(page):
        token = "".join(label.split())
        # A narrow column or vertical caption can be part of the actual report.
        stamp = re.fullmatch(r"copy|confidential|复印件|副本|机密|保密", token, re.I)
        if stamp and box.height > box.width and (box.x1 <= bounds.x0 + side or box.x0 >= bounds.x1 - side):
            continue
        # Only collapse repeated stamps or translucent overlays. Count repeated measurements separately.
        if stamp or translucent:
            if token in marks:
                continue
            marks.add(token)
        characters += len(token)
        if coverage < 0.8 and characters >= 64:
            return False
        if re.fullmatch(r"(?:page|第)?\d+(?:(?:/|of|页共)\d+)?页?", token, re.I):
            continue
        if not any(box.intersects(rect) for rect in placements):
            if coverage < 0.8 and bounds.y0 + margin < (box.y0 + box.y1) / 2 < bounds.y1 - margin:
                return False
            separate |= not (stamp or translucent)
    # Keep a printed title outside the image even if the table uses most of the sheet.
    return not (separate and _has_picture_grid(page))


def _has_picture_grid(page: fitz.Page) -> bool:
    from documents.pdf.scan_grid import embedded_grids

    return any(embedded_grids(page, -page.rotation))


def page_needs_transcription(page: fitz.Page) -> bool:
    """A native caption does not make the cells of an embedded scan readable."""
    return page_scanned(page) or _has_picture_grid(page)


def scanned_pages(path: str | Path) -> list[int]:
    if Path(path).suffix.lower() != ".pdf":
        return []
    with fitz.open(path) as document:
        return [page.number + 1 for page in document if page_needs_transcription(page)]


def pdf_line_regions(path: str) -> Iterator[tuple[int, list[tuple[str, list[float]]]]]:
    """Yield each page with its ordered text lines and their original bounding boxes."""
    with fitz.open(path) as document:
        for page in document:
            lines = [(text.strip(), list(box)) for text, box, _ in printed_lines(page)]
            yield page.number + 1, lines


def word_body_paragraphs(path: str | Path) -> Iterator[tuple[str, dict]]:
    """Return the literal paragraph text in source order, including paragraphs inside tables."""
    with zipfile.ZipFile(path) as archive:
        xml = archive.read("word/document.xml")
    matches = list(re.finditer(rb"<w:p[ >].*?</w:p>", xml, re.S))
    for match, location in zip(matches, _word_paragraph_locations(xml, matches), strict=True):
        yield re.sub(rb"<[^>]+>", b"", match.group()).decode("utf-8", "ignore"), location


def _word_paragraph_locations(xml: bytes, matches: list[re.Match[bytes]]) -> Iterator[dict]:
    """Bind literal byte ranges to Word's body paragraphs and logical (merged) table cells."""
    from xml.parsers import expat

    from docx.oxml import parse_xml
    from docx.oxml.ns import qn
    from lxml.etree import XMLSyntaxError

    # Expat exposes byte positions. python-docx owns Word's paragraph numbering and table grid.
    # Join by XML element order, so equal text in several paragraphs cannot pick the wrong one.
    offsets: list[int] = []
    open_paragraphs: list[int] = []
    closing_tags: dict[int, int] = {}
    word_paragraph = "http://schemas.openxmlformats.org/wordprocessingml/2006/main p"
    parser = expat.ParserCreate(namespace_separator=" ")

    def start(name, attributes):
        if name == word_paragraph:
            offsets.append(parser.CurrentByteIndex)
            open_paragraphs.append(parser.CurrentByteIndex)

    def end(name):
        if name == word_paragraph:
            closing_tags[open_paragraphs.pop()] = parser.CurrentByteIndex

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    by_offset: dict[int, dict] = {}
    try:
        parser.Parse(xml, True)
        root = parse_xml(xml)
        body = root.find(qn("w:body"))
        if body is not None:
            native = {p: {"kind": "docx_paragraph", "paragraph": i} for i, p in enumerate(body.p_lst, 1)}
            for table_no, table in enumerate(body.tbl_lst, 1):
                for row_no, row in enumerate(table.tr_lst, 1):
                    for cell in row.tc_lst:
                        location = {"kind": "docx_cell", "table": table_no, "row": row_no, "column": cell.grid_offset + 1}
                        native.update((p, location) for p in cell.p_lst)
            by_offset = {offset: native[p] for offset, p in zip(offsets, root.iter(qn("w:p")), strict=True) if p in native}
    except (expat.ExpatError, XMLSyntaxError, ValueError):
        # Part text can remain readable when its Word layout cannot be reconstructed.
        pass
    for match in matches:
        if match.start() in by_offset and closing_tags.get(match.start()) == match.end() - len(b"</w:p>"):
            yield by_offset[match.start()]
        else:
            yield {"kind": "file_version", "part": "word/document.xml", "bytes": f"{match.start()}-{match.end() - 1}"}


def unread_text_reason(path: str | Path) -> str | None:
    """Describe the physical content outside a text search, or None for complete coverage."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        with fitz.open(path) as document:
            blank_pages = [str(page.number + 1) for page in document if not printed_text(page).strip()]
            pictured = [str(page.number + 1) for page in document if page.get_images()]
        if blank_pages:
            return f"原件第{'、'.join(blank_pages)}页没有文字层"
        if pictured:
            return f"原件第{'、'.join(pictured)}页含图片"
    if suffix == ".xls":
        return "xls原件中的图片和文本框未能读取"
    if suffix in {".xlsx", ".xlsm"}:
        with zipfile.ZipFile(path) as archive:
            if any(name.lower().startswith(("xl/drawings/", "xl/media/", "xl/richdata/")) for name in archive.namelist()):
                return "原件含图片或文本框，其中的文字未能读取"
    return None


def has_word_headers_or_media(path: str | Path) -> bool:
    with zipfile.ZipFile(path) as archive:
        return any(name.startswith(("word/header", "word/footer", "word/media/")) for name in archive.namelist())


def original_text(path: str) -> str:
    """The plain text of a same-round original: a PDF's text layer, a spreadsheet's cells, a Word document's paragraphs."""
    suffix = Path(path).suffix.lower()
    if suffix == ".pdf":
        return "\n".join(pdf_page_text(path))
    if suffix in {".xlsx", ".xlsm", ".xls"}:
        book = load_excel_workbook(path)
        try:
            return "\n".join(str(value) for sheet in book.worksheets for row in _sheet_values(path, sheet) for value in row if value is not None)
        finally:
            book.close()
    if suffix == ".docx":
        with zipfile.ZipFile(path) as archive:
            return re.sub(r"<[^>]+>", " ", archive.read("word/document.xml").decode("utf-8", "ignore"))
    return ""
