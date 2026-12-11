"""Shared DOCX PSW graphic carrier check."""

from __future__ import annotations

from xml.etree import ElementTree
from zipfile import ZipFile


def _no_opaque_docx_graphics(path: str) -> bool:
    """Only admit absence when no unparsed graphic carrier remains."""
    try:
        with ZipFile(path) as archive:
            parts = archive.infolist()
            if any(item.filename.startswith(("word/media/", "word/embeddings/", "word/fonts/", "word/footnotes", "word/endnotes", "word/comments")) for item in parts):
                return False
            xml_parts = [item for item in parts if item.filename.startswith("word/") and item.filename.endswith((".xml", ".rels"))]
            if sum(item.file_size for item in xml_parts) > 10_000_000:
                return False
            opaque = {"drawing", "pict", "object", "shape", "graphic", "chart", "sym", "AlternateContent", "oMath", "oMathPara"}
            for item in xml_parts:
                root = ElementTree.fromstring(archive.read(item.filename))
                if any(
                    node.tag.rsplit("}", 1)[-1] in opaque or (node.tag.endswith("Relationship") and str(node.get("Type", "")).rsplit("/", 1)[-1] in {"image", "oleObject", "package", "chart", "font"})
                    for node in root.iter()
                ):
                    return False
        return True
    except Exception:
        return False


__all__ = ["_no_opaque_docx_graphics"]
