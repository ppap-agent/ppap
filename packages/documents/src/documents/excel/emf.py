"""Text records from embedded Windows Enhanced Metafiles."""

import io
import struct
from pathlib import Path
from xml.etree import ElementTree as ET

from documents.excel.drawing_anchors import _drawing_object


def framed_inscription(data: bytes) -> str | None:
    """Read a simple placed imprint: a single inscription inside a matching ink outline.

    Recognize only the small native shape we can substantiate. An unframed
    text object, unsupported drawing or changed coordinate space goes to the
    original visual reader, not to a negative conclusion.
    """
    # Other shapes, clipping, drawing options and alternate formats need a renderer.
    if len(data) < 88 or struct.unpack_from("<I", data)[0] != 1 or data[40:44] != b" EMF" or struct.unpack_from("<I", data, 48)[0] != len(data):
        return None
    pens = {}
    pen = ink = None
    caption = None
    frame = None
    position = 0
    while position + 8 <= len(data):
        kind, size = struct.unpack_from("<II", data, position)
        if size < 8 or position + size > len(data):
            return None
        record = memoryview(data)[position : position + size]
        position += size
        if kind == 14:
            if position != len(data):
                return None
            break
        if kind == 38 and size >= 28:  # EMR_CREATEPEN
            handle, style, _, _, colour = struct.unpack_from("<IIiiI", record, 8)
            pens[handle] = None if style & 15 == 5 else colour
        elif kind == 37 and size >= 12:  # EMR_SELECTOBJECT
            handle = struct.unpack_from("<I", record, 8)[0]
            if handle in pens or handle in (0x80000006, 0x80000007, 0x80000008, 0x80000013):
                pen = pens.get(handle)
        elif kind == 40 and size >= 12:
            pens.pop(struct.unpack_from("<I", record, 8)[0], None)
        elif kind == 24 and size >= 12:  # EMR_SETTEXTCOLOR
            ink = struct.unpack_from("<I", record, 8)[0]
        elif kind == 84 and size >= 76:  # EMR_EXTTEXTOUTW
            x, y, count, offset = struct.unpack_from("<iiII", record, 36)
            if caption is not None or ink is None or len(set(ink.to_bytes(4, "little")[:3])) == 1 or struct.unpack_from("<I", record, 52)[0] or offset < 76 or offset + count * 2 > size:
                return None
            caption = (x, y, ink, bytes(record[offset : offset + count * 2]).decode("utf-16-le", "replace"))
        elif kind in (4, 87) and pen is not None:  # POLYLINE / POLYLINE16: an unfilled closed rectangle
            point = "<hh" if kind == 87 else "<ii"
            if frame is not None or size != 28 + 5 * struct.calcsize(point) or struct.unpack_from("<I", record, 24)[0] != 5:
                return None
            points = list(struct.iter_unpack(point, record[28:]))
            if points[0] != points[-1] or len(set(points)) != 4 or any(x != u and y != v for (x, y), (u, v) in zip(points, points[1:])):
                return None
            xs, ys = zip(*points)
            frame = (min(xs), min(ys), max(xs), max(ys), pen)
        elif kind in (9, 10, 11, 12, 17, 31, 32):  # placement and scale must be common to both records
            if caption is not None or frame is not None:
                return None
        elif kind == 22 and size >= 12 and not struct.unpack_from("<I", record, 8)[0] & 1:
            continue  # text uses its own recorded reference point, not the current cursor
        elif kind == 70 and size >= 20 and record[12:20] == b"GDIC\x01\x00\x00\x80":
            continue  # embedded legacy WMF; not a second drawing in this EMF stream
        elif kind == 75 and size == 16 and struct.unpack_from("<II", record, 8) == (0, 5):
            continue  # reset clip to default
        elif kind == 20 and size >= 12 and (struct.unpack_from("<I", record, 8)[0] == 13 or frame is not None and caption is not None):
            continue  # normal copy-pen, or state changed after the artwork
        elif kind not in (1, 18, 25, 39, 48, 49, 52, 82):
            return None
    else:
        return None  # no EOF
    if caption is not None and frame is not None and position == len(data):
        x, y, ink, text = caption
        x0, y0, x1, y1, outline = frame
        if ink == outline and x0 < x < x1 and y0 < y < y1:
            return text
    return None


def _whole_picture(anchor: ET.Element, relationship: str) -> bool:
    """The embedded picture alone must account for the entire anchored object."""
    picture = _drawing_object(anchor, "pic")
    if picture is None:
        return False
    identity = picture.find("{*}nvPicPr/{*}cNvPr")
    fill = picture.find("{*}blipFill")
    if identity is None or identity.get("hidden") in {"1", "true"} or fill is None:
        return False
    blip = fill.find("{*}blip")
    embed = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"
    if blip is None or blip.get(embed) != relationship or any(node.tag.rsplit("}", 1)[-1] != "extLst" for node in blip):
        return False
    # A cropped, tiled or masked original cannot establish what the sheet actually displays.
    geometry = picture.find("{*}spPr/{*}prstGeom")
    return (
        geometry is not None
        and geometry.get("prst") == "rect"
        and fill.find("{*}stretch") is not None
        and not any(value != "0" for rect in (*fill.findall("{*}srcRect"), *fill.findall("{*}stretch/{*}fillRect")) for value in rect.attrib.values())
    )


def placed_inscriptions(path: Path, data: dict, *, whole_picture: bool = False):
    """Framed inscriptions in placed EMFs, with their own table and anchor."""
    if data["source"]["format"] not in {".xlsx", ".xlsm"}:
        return []
    import hashlib
    import zipfile

    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != data["source"]["sha256"]:
        raise ValueError("Source changed while reading placed graphics")
    found = []
    drawings: dict[str, ET.Element] = {}
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        for table in data["tables"]:
            for visual in table.get("visual_evidence", []):
                for reference in visual.get("references", []):
                    if str(reference.get("part", "")).lower().endswith(".emf"):
                        if whole_picture:
                            if visual["kind"] not in {"oneCellAnchor", "twoCellAnchor"} or len(visual["references"]) != 1:
                                continue
                            source = visual["source"]
                            part = source["part"]
                            if part not in drawings:
                                drawings[part] = ET.fromstring(archive.read(part))
                            if not _whole_picture(drawings[part][source["anchor_index"] - 1], reference["relationship_id"]):
                                continue
                        text = framed_inscription(archive.read(reference["part"]))
                        if text:
                            found.append((table, visual, text))
    return found
