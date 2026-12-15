"""Read embedded BIFF8 and OOXML pictures (including GroupShape and OLE preview streams) and their one-based cell anchors."""

from __future__ import annotations

import posixpath
import re
import struct
import zipfile
import zlib
from xml.etree import ElementTree as ET

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_XDR_NS = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
_VML_NS = "urn:schemas-microsoft-com:vml"
_VML_EXCEL_NS = "urn:schemas-microsoft-com:office:excel"
_VML_OFFICE_NS = "urn:schemas-microsoft-com:office:office"


def _dib_to_bmp(dib: bytes) -> bytes | None:
    if len(dib) < 16:
        return None
    header_size = struct.unpack_from("<I", dib, 0)[0]
    if header_size < 12 or header_size > len(dib):
        return None
    if header_size == 12:
        planes, bpp = struct.unpack_from("<HH", dib, 8)
        used = 0
        compression = 0
        entry_bytes = 3
    else:
        planes, bpp, compression = struct.unpack_from("<HHI", dib, 12)
        used = struct.unpack_from("<I", dib, 32)[0] if header_size >= 36 else 0
        entry_bytes = 4
    if planes != 1 or bpp == 0:
        return None
    palette_entries = used if used else ((1 << bpp) if bpp <= 8 else 0)
    extra_masks = 12 if compression == 3 and header_size == 40 else 0
    pixel_offset = 14 + header_size + extra_masks + palette_entries * entry_bytes
    if pixel_offset > 14 + len(dib):
        return None
    return b"BM" + struct.pack("<III", 14 + len(dib), 0, pixel_offset) + dib


def _metafile_blip(blob: bytes, instance: int) -> bytes | None:
    # MS-ODRAW §2.2.24/2.2.25: 1 or 2 16-byte UIDs followed by 34-byte OfficeArtMetafileHeader.
    two_uids = instance in (0x3D5, 0x217)
    header_offset = 32 if two_uids else 16
    if len(blob) < header_offset + 34:
        return None
    compression = blob[header_offset + 32]
    payload = blob[header_offset + 34 :]
    if compression == 0:
        try:
            return zlib.decompress(payload)
        except zlib.error:
            return None
    if compression == 0xFE:
        return payload
    return None


def xls_pictures(path: str, sheet: str) -> list[tuple[tuple[int, int, int, int], bytes | None]]:
    """(one-based anchor (top, left, bottom, right), picture bytes) of each picture on one sheet of a BIFF8 workbook."""
    import olefile

    with olefile.OleFileIO(path) as document:
        stream = document.openstream("Workbook" if document.exists("Workbook") else "Book").read()
    names, group, drawing, current, previous, position = {}, bytearray(), bytearray(), None, None, 0
    while position + 4 <= len(stream):
        kind, size = struct.unpack_from("<HH", stream, position)
        data = stream[position + 4 : position + 4 + size]
        if kind == 0x0085:
            length, wide = data[6], data[7]
            names[struct.unpack_from("<I", data)[0]] = data[8 : 8 + length * (2 if wide else 1)].decode("utf-16-le" if wide else "latin-1")
        elif kind == 0x00EB or kind == 0x003C and previous == 0x00EB:
            group.extend(data)
        elif kind == 0x0809:
            current = names.get(position)
        elif kind == 0x000A:
            current = None
        elif current == sheet and (kind == 0x00EC or kind == 0x003C and previous == 0x00EC):
            drawing.extend(data)
        if kind != 0x003C:
            previous = kind
        position += 4 + size

    def art(blob: bytes, start: int, end: int):
        while start + 8 <= end:
            header, kind, size = struct.unpack_from("<HHI", blob, start)
            yield header >> 4, kind, start + 8, min(start + 8 + size, end), header & 0xF == 0xF
            start += 8 + size

    store: list[bytes | None] = []

    def blips(start: int, end: int) -> None:
        for _instance, kind, begin, finish, container in art(bytes(group), start, end):
            if container:
                blips(begin, finish)
            elif kind == 0xF007 and finish - begin >= 36:
                name = group[begin + 33]
                embedded = next(iter(art(bytes(group), begin + 36 + name, finish)), None)
                if embedded is None:
                    store.append(None)
                else:
                    instance, blip_kind, data, stop, _ = embedded
                    if blip_kind in (0xF01D, 0xF01E, 0xF029):
                        store.append(bytes(group[data + 16 * (1 + (instance & 1)) + 1 : stop]))
                    elif blip_kind == 0xF01F:
                        store.append(_dib_to_bmp(bytes(group[data + 16 * (1 + (instance & 1)) + 1 : stop])))
                    elif blip_kind in (0xF01A, 0xF01B):
                        store.append(_metafile_blip(bytes(group[data:stop]), instance))
                    else:
                        store.append(None)

    blips(0, len(group))
    blob = bytes(drawing)
    found: list[tuple[tuple[int, int, int, int], bytes | None]] = []

    def walk(start: int, end: int) -> None:
        for _instance, kind, begin, finish, container in art(blob, start, end):
            if kind == 0xF004:
                anchor, picture = None, None
                for count, part, data, stop, inner in art(blob, begin, finish):
                    if inner:
                        walk(data, stop)
                    elif part == 0xF010 and stop - data >= 18:
                        _flag, left, _dx, top, _dy, right, _dx2, bottom, _dy2 = struct.unpack_from("<9H", blob, data)
                        anchor = (top + 1, left + 1, bottom + 1, right + 1)
                    elif part == 0xF00B:
                        for index in range(count):
                            code, value = struct.unpack_from("<HI", blob, data + 6 * index)
                            if code & 0x3FFF == 0x0104:
                                picture = value
                if anchor is not None and picture:
                    found.append((anchor, store[picture - 1] if picture <= len(store) else None))
            elif container:
                walk(begin, finish)

    walk(0, len(blob))
    return found


def _resolve_rel_target(base_part: str, target: str) -> str | None:
    if not target or any(ch in target for ch in ("\\", ":", "?", "#", "%", "\x00")):
        return None
    resolved = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(posixpath.dirname(base_part), target))
    if resolved in (".", "..") or resolved.startswith("../"):
        return None
    return resolved


def _part_rels(archive: zipfile.ZipFile, part: str, names: set[str]) -> dict[str, str]:
    rel_part = posixpath.join(posixpath.dirname(part), "_rels", posixpath.basename(part) + ".rels")
    if rel_part not in names:
        return {}
    found: dict[str, str] = {}
    for node in ET.fromstring(archive.read(rel_part)):
        if node.get("TargetMode") == "External":
            continue
        rid = node.get("Id")
        resolved = _resolve_rel_target(part, node.get("Target", ""))
        if rid and resolved and resolved in names:
            found[rid] = resolved
    return found


def _xdr_anchor_box(node: ET.Element) -> tuple[int, int, int, int] | None:
    start = next((c for c in node if c.tag.rsplit("}", 1)[-1] == "from"), None)
    if start is None:
        return None
    end_node = next((c for c in node if c.tag.rsplit("}", 1)[-1] == "to"), None)
    end = end_node if end_node is not None else start

    def coord(marker: ET.Element) -> tuple[int, int]:
        vals = {c.tag.rsplit("}", 1)[-1]: int(c.text or 0) for c in marker if c.tag.rsplit("}", 1)[-1] in {"row", "col"}}
        return vals.get("row", 0) + 1, vals.get("col", 0) + 1

    r1, c1 = coord(start)
    r2, c2 = coord(end)
    return (min(r1, r2), min(c1, c2), max(r1, r2), max(c1, c2))


def _iter_blips(node: ET.Element) -> list[str]:
    found: list[str] = []
    for child in node:
        local = child.tag.rsplit("}", 1)[-1]
        if local == "AlternateContent":
            choice = child.find(f"{{{_MC_NS}}}Choice")
            fallback = child.find(f"{{{_MC_NS}}}Fallback")
            branch = choice if choice is not None and choice.find(f".//{{{_A_NS}}}blip") is not None else fallback
            if branch is not None:
                found.extend(_iter_blips(branch))
        elif local == "blip":
            if rid := child.get(f"{{{_REL_NS}}}embed"):
                found.append(rid)
        else:
            found.extend(_iter_blips(child))
    return list(dict.fromkeys(found))


def _vml_anchor_box(shape: ET.Element) -> tuple[int, int, int, int] | None:
    anchor_text = next((n.text for n in shape.iter(f"{{{_VML_EXCEL_NS}}}Anchor") if n.text), None)
    if not anchor_text:
        return None
    parts = [p.strip() for p in anchor_text.split(",")]
    if len(parts) != 8 or not all(re.fullmatch(r"\d+", p) for p in parts):
        return None
    c1, _dx1, r1, _dy1, c2, _dx2, r2, _dy2 = (int(p) for p in parts)
    return (min(r1, r2) + 1, min(c1, c2) + 1, max(r1, r2) + 1, max(c1, c2) + 1)


def xlsx_pictures(path: str, sheet: str) -> list[tuple[tuple[int, int, int, int], bytes | None]]:
    from documents.excel.visual import _sheet_part, sheet_rich_cells

    found: list[tuple[tuple[int, int, int, int], bytes | None]] = []
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        sheet_part = _sheet_part(archive, sheet)
        sheet_xml = ET.fromstring(archive.read(sheet_part))
        sheet_rels = _part_rels(archive, sheet_part, names)

        # 1. DrawingML pictures, including blips nested inside GroupShapes and AlternateContent.
        for drawing_ref in sheet_xml.iter(f"{{{_MAIN_NS}}}drawing"):
            drawing_part = sheet_rels.get(drawing_ref.get(f"{{{_REL_NS}}}id", ""))
            if not drawing_part:
                continue
            drawing_xml = ET.fromstring(archive.read(drawing_part))
            drawing_rels = _part_rels(archive, drawing_part, names)
            for top_node in drawing_xml:
                local = top_node.tag.rsplit("}", 1)[-1]
                if local == "AlternateContent":
                    choice = top_node.find(f"{{{_MC_NS}}}Choice")
                    fallback = top_node.find(f"{{{_MC_NS}}}Fallback")
                    source_branch = choice if choice is not None and len(choice) else fallback
                    anchors = [n for n in (source_branch if source_branch is not None else ()) if n.tag.rsplit("}", 1)[-1] in {"twoCellAnchor", "oneCellAnchor"}]
                elif local in {"twoCellAnchor", "oneCellAnchor"}:
                    anchors = [top_node]
                else:
                    anchors = []
                for anchor in anchors:
                    box = _xdr_anchor_box(anchor)
                    if box is None:
                        continue
                    for rid in _iter_blips(anchor):
                        media_part = drawing_rels.get(rid)
                        found.append((box, archive.read(media_part) if media_part else None))

        # 2. Embedded OLE objects (<oleObject><objectPr r:id="..."><anchor>...), deduplicating AlternateContent fallbacks.
        ole_handled_shapes: set[str] = set()
        fallback_oles: set[ET.Element] = set()
        for alt in sheet_xml.iter(f"{{{_MC_NS}}}AlternateContent"):
            placed_ids = {
                ole.get("shapeId") for ole in alt.findall(f"{{{_MC_NS}}}Choice/{{{_MAIN_NS}}}oleObject") if ole.get("shapeId") and any(n.tag.rsplit("}", 1)[-1] == "anchor" for n in ole.iter())
            }
            fallback_oles.update(ole for ole in alt.findall(f"{{{_MC_NS}}}Fallback/{{{_MAIN_NS}}}oleObject") if ole.get("shapeId") in placed_ids)

        unplaced_ole_shapes: set[str] = set()
        for ole in sheet_xml.iter(f"{{{_MAIN_NS}}}oleObject"):
            if ole in fallback_oles:
                continue
            shape_id = (ole.get("shapeId") or "").lstrip("_x0000_s")
            obj_pr = ole.find(f"{{{_MAIN_NS}}}objectPr")
            anchor_el = next((n for n in (obj_pr.iter() if obj_pr is not None else ()) if n.tag.rsplit("}", 1)[-1] == "anchor"), None)
            box = _xdr_anchor_box(anchor_el) if anchor_el is not None else None
            preview_part = sheet_rels.get(obj_pr.get(f"{{{_REL_NS}}}id", "")) if obj_pr is not None else None
            if box is not None:
                if shape_id:
                    ole_handled_shapes.add(shape_id)
                found.append((box, archive.read(preview_part) if preview_part else None))
            elif shape_id:
                unplaced_ole_shapes.add(shape_id)

        # 3. Legacy VML shapes with <v:imagedata> or OLE shape bindings (excluding cell comment popups).
        for legacy_ref in sheet_xml.iter(f"{{{_MAIN_NS}}}legacyDrawing"):
            vml_part = sheet_rels.get(legacy_ref.get(f"{{{_REL_NS}}}id", ""))
            if not vml_part:
                continue
            vml_xml = ET.fromstring(archive.read(vml_part))
            vml_rels = _part_rels(archive, vml_part, names)
            for shape in vml_xml.iter():
                if shape.tag.rsplit("}", 1)[-1] not in {"shape", "image", "rect", "roundrect"}:
                    continue
                if any(c.get("ObjectType") == "Note" for c in shape.iter()):
                    continue
                spid_raw = shape.get(f"{{{_VML_OFFICE_NS}}}spid") or shape.get("id") or ""
                spid = spid_raw.rsplit("_s", 1)[-1] if "_s" in spid_raw else spid_raw
                if spid and spid in ole_handled_shapes:
                    continue
                imagedata = next((c for c in shape.iter() if c.tag.rsplit("}", 1)[-1] == "imagedata"), None)
                rel_id = (imagedata.get(f"{{{_VML_OFFICE_NS}}}relid") or imagedata.get(f"{{{_REL_NS}}}id")) if imagedata is not None else None
                is_ole = bool(spid and spid in unplaced_ole_shapes) or any(c.tag.rsplit("}", 1)[-1] == "OLEObject" for c in vml_xml.iter() if c.get("ShapeID") in {shape.get("id"), spid_raw})
                if rel_id is None and not is_ole:
                    continue
                box = _vml_anchor_box(shape)
                if box is None:
                    continue
                media_part = vml_rels.get(rel_id) if rel_id else None
                found.append((box, archive.read(media_part) if media_part else None))
                if spid:
                    unplaced_ole_shapes.discard(spid)

    for cell in sheet_rich_cells(path, sheet):
        if cell.area is None:
            raise ValueError("Unlocated in-cell image")
        # openpyxl exposes no pixels for rich values. File order does not identify their media.
        found.append((cell.area, None))
    return found
