"""Source-located native text fragments for frozen original readers."""

from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from documents.original import snapshot

from audit.contracts import AuditInput


def _source(audit: AuditInput, cache: dict[Any, Any]) -> tuple[Path, str]:
    path = Path(str(audit.file_metadata.get("source_pdf_url") or audit.file_url))
    if not path.is_file():
        raise FileNotFoundError("A local original source is required")
    if path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("Source exceeds the native read limit")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    expected = audit.file_metadata.get("source_sha256") or audit.file_metadata.get("sha256")
    if (expected and expected != digest) or cache.get("source_sha256", digest) != digest:
        raise ValueError("Frozen source changed")
    cache["source_sha256"] = digest
    return path, digest


def _fragments(path: Path) -> tuple[list[dict[str, Any]], bool]:
    if path.suffix.lower() in {".txt", ".md"}:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
        return [{"locator": {"kind": "text_line", "line": index}, "text": line} for index, line in enumerate(lines, 1) if line.strip()], True
    data = snapshot(path)
    fragments: list[dict[str, Any]] = []
    complete = True
    if data.get("pages"):
        for page in data["pages"]:
            complete = complete and bool(page.get("text", "").strip()) and not page.get("image_count")
            for index, block in enumerate(page["blocks"]):
                if block["text"].strip():
                    fragments.append({"locator": {"kind": "pdf_block", "page": page["page"], "block": index + 1, "bbox": block["bbox"]}, "text": block["text"]})
        return fragments, complete
    for paragraph in data.get("paragraphs", []):
        if paragraph["text"].strip():
            fragments.append({"locator": {"kind": "docx_paragraph", "paragraph": int(paragraph["location"].split(":")[1])}, "text": paragraph["text"]})
    for table in data.get("tables", []):
        complete = complete and not table.get("visual_evidence")
        for address, item in table["cells"].items():
            if item.get("state") != "known":
                complete = False
                continue
            if item.get("anchor", address) != address or item.get("value") is None:
                continue
            from openpyxl.utils.cell import coordinate_to_tuple

            from audit.evidence import cell_locator

            row, column = coordinate_to_tuple(address)
            locator = cell_locator(data["source"]["format"], table["id"], row, column).model_dump()
            fragments.append({"locator": locator, "text": str(item["value"])})
    if path.suffix.lower() == ".docx":
        # The snapshot reads body paragraphs/tables, not headers or drawings.
        with zipfile.ZipFile(path) as archive:
            extra_parts = any(name.startswith(("word/header", "word/footer", "word/footnotes", "word/endnotes", "word/media/")) for name in archive.namelist())
            visual_objects = any(element.tag.rsplit("}", 1)[-1] in {"drawing", "pict", "object", "altChunk"} for element in ET.fromstring(archive.read("word/document.xml")).iter())
        complete = complete and not extra_parts and not visual_objects
    return fragments, complete
