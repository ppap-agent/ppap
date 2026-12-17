"""Locate warrant stamps and signatures in the original Word document."""

from __future__ import annotations

import base64
from collections.abc import Sequence
from io import BytesIO
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree
from zipfile import ZipFile

from documents.images import visible_rgb
from documents.word import WordBlock, WordDocument, WordParagraphBlock, WordTableBlock
from PIL import Image

from audit.engine.checkers.ocr_visual_facts import OcrImage, observe_ocr_images
from audit.engine.checkers.psw_visual_evidence import PSW_RULE_FIELDS, SIGNATURE_IMAGE_DESCRIPTION
from audit.tools.audit_ir import Read
from audit.tools.read import evidence_source
from audit.tools.visual import VisualFactsUnavailable

if TYPE_CHECKING:
    from audit.tools.carrier_proofs import _DocxLocatorMap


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


def _document_text(document: WordDocument) -> str:
    lines: list[str] = []

    def visit(blocks: Sequence[WordBlock]) -> None:
        for block in blocks:
            if isinstance(block, WordParagraphBlock):
                if block.text.strip():
                    lines.append(f"{block.source.part}:{block.source.path}: {block.text}")
            elif isinstance(block, WordTableBlock):
                for cell in block.cells:
                    if cell.origin:
                        visit(cell.blocks)

    visit((*document.blocks, *document.headers, *document.footers))
    return "\n".join(lines)


def read_psw_word_images(dmap: _DocxLocatorMap, version: str, *, signature_image_only: bool = False) -> tuple[dict[str, object], list[tuple[str, Read[Any]]]]:
    """Read the shared signature and stamp fields once, keeping each observation at its original location."""
    images: list[OcrImage] = []
    for item in dmap.images:
        payload = base64.b64decode(item.data_url.split(",", 1)[-1], validate=True)
        with Image.open(BytesIO(payload)) as original:
            width, height = original.size
            if width * height > 12_000_000:
                raise VisualFactsUnavailable("原件图像超出本次有界读取范围，尚不能确认视觉事实。")
            original.load()
            output = BytesIO()
            visible_rgb(original).save(output, format="PNG")
        locator = {
            "kind": "docx_image",
            "part": item.evidence.source.part,
            "path": item.evidence.source.path,
            "file_version_id": version,
            "coordinate_system": "image_pixels",
            "bbox": [0, 0, width, height],
            "scope": "docx:psw",
            "context": True,
        }
        images.append(OcrImage(output.getvalue(), locator, width, height))
    fields = {field: description for number in (3, 5) for field, description in PSW_RULE_FIELDS[number].items()}
    if signature_image_only:
        fields["authorized_signature_present"] = SIGNATURE_IMAGE_DESCRIPTION
    located: list[tuple[str, Read[Any]]] = []

    def witness(raw: dict[str, Any], excerpt: str, *, visual: bool = False) -> None:
        if raw.get("coverage") == "conflicting":
            return
        locator = dmap.source_locator(raw["part"], raw["path"]) if raw.get("kind") == "docx_image" else raw
        if locator is not None:
            source = evidence_source(version, locator, excerpt, visual=visual)
            located.append((str(raw.get("fact") or ""), Read(raw.get("observed_value"), source)))

    facts = observe_ocr_images(images, fields, witness, context=_document_text(dmap.document))
    return facts, located
