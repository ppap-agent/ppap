"""Source-located native text fragments for frozen original readers."""

from __future__ import annotations

import zipfile
from xml.etree import ElementTree as ET

from documents.original import Original
from openpyxl.utils.cell import coordinate_to_tuple

from audit.evidence import cell_locator
from audit.models import Locator, PdfBlock, WordParagraph


def native_fragments(doc: Original) -> dict[Locator, str]:
    """Only complete native records may support an unconditional release."""
    path = doc.path
    data = doc.snapshot
    fragments: dict[Locator, str] = {}
    complete = True
    if data.get("pages"):
        for page in data["pages"]:
            if not page.get("text", "").strip() or page.get("image_count") or page.get("state") not in {None, "known"}:
                return {}
            for index, block in enumerate(page["blocks"]):
                if block["text"].strip():
                    fragments[PdfBlock(page=page["page"], block=index + 1)] = block["text"]
        return fragments
    for paragraph in data.get("paragraphs", []):
        if paragraph["text"].strip():
            fragments[WordParagraph(paragraph=int(paragraph["location"].split(":")[1]))] = paragraph["text"]
    for table in data.get("tables", []):
        complete = complete and not table.get("visual_evidence")
        for address, item in table["cells"].items():
            if item.get("state") != "known":
                complete = False
                continue
            if item.get("anchor", address) != address or item.get("value") is None:
                continue
            row, column = coordinate_to_tuple(address)
            fragments[cell_locator(data["source"]["format"], table["id"], row, column)] = str(item["value"])
    if path.suffix.lower() == ".docx":
        # The snapshot reads body paragraphs/tables, not headers or drawings.
        with zipfile.ZipFile(path) as archive:
            extra_parts = any(name.startswith(("word/header", "word/footer", "word/footnotes", "word/endnotes", "word/media/")) for name in archive.namelist())
            visual_objects = any(element.tag.rsplit("}", 1)[-1] in {"drawing", "pict", "object", "altChunk"} for element in ET.fromstring(archive.read("word/document.xml")).iter())
        complete = complete and not extra_parts and not visual_objects
    return fragments if complete else {}
