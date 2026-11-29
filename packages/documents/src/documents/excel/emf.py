"""Text records from embedded Windows Enhanced Metafiles."""

import io
from pathlib import Path


def emf_text(data: bytes) -> list[str]:
    """Strings an EMF picture draws as text (EMR_EXTTEXTOUTW records); its shapes stay unread."""
    import struct

    texts, position = [], 0
    while position + 8 <= len(data):
        kind, size = struct.unpack_from("<II", data, position)
        if size < 8 or position + size > len(data):
            break
        if kind == 84 and size >= 76:
            count, offset = struct.unpack_from("<II", data, position + 44)
            if offset + 2 * count <= size:
                texts.append(data[position + offset : position + offset + 2 * count].decode("utf-16-le", "replace"))
        position += size
    return texts


def placed_texts(path: Path, data: dict):
    """Text drawn inside each placed EMF picture, with the table and the anchor it sits on."""
    if data["source"]["format"] not in {".xlsx", ".xlsm"}:
        return []
    import hashlib
    import zipfile

    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != data["source"]["sha256"]:
        raise ValueError("Source changed while reading placed graphics")
    found = []
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        for table in data["tables"]:
            for visual in table.get("visual_evidence", []):
                for reference in visual.get("references", []):
                    if str(reference.get("part", "")).lower().endswith(".emf"):
                        text = "".join(emf_text(archive.read(reference["part"])))
                        if text.strip():
                            found.append((table, visual, text))
    return found
