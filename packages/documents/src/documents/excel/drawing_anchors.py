"""Resolve spreadsheet drawings and controls to their original worksheet cells."""

from __future__ import annotations

import functools
import posixpath
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple
from xml.etree import ElementTree as ET

from openpyxl.utils.cell import coordinate_to_tuple, range_boundaries

from documents.read_limits import ReadLimits, within
from documents.table.address import ref

_XLSX_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_XLSX_SS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_XLSX_DRAWING = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
_DRAWINGML = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
# DrawingML ST_Coordinate, integer EMUs (ISO/IEC 29500-1 §20.1.10.16).
_XLSX_COORDINATE_MIN = -27273042329600
_XLSX_COORDINATE_MAX = 27273042316900
_XLSX_EMU_PER_POINT = 12700
# The narrowest digit of a common default font is 5 pixels at 9525 EMU each.
_XLSX_EMU_PER_CHARACTER = 5 * 9525
_XlsxExtents = tuple[dict[int, int], int, list[tuple[int, int, int]], int]
_XLSX_LIMITS = {"row": 1048576, "column": 16384}
_XLSX_ANCHORS = {"twoCellAnchor", "oneCellAnchor", "absoluteAnchor"}
_CONNECTOR_GEOMETRIES = {"line", "straightConnector1", *(f"{kind}Connector{n}" for kind in ("bent", "curved") for n in range(2, 6))}
# Objects whose native placement names cells; their reach can be bounded.
_XLSX_BOUNDED_KINDS = {"twoCellAnchor", "oneCellAnchor", "control", "oleObject", "legacyDrawing"}
# An endpoint walking farther than this is bounded only by the sheet edge.
_XLSX_REACH_CELLS = 1024
_VML = "urn:schemas-microsoft-com:office:excel"
_EMU_PER_PIXEL = 9525


def _archive_target(part: str, target: str) -> str:
    # Relationship targets are archive names, never filesystem paths or URLs.
    if not target or any(char in target for char in ("\\", ":", "?", "#", "%", "\x00")):
        raise ValueError("Invalid visual relationship target")
    result = posixpath.normpath(posixpath.join(posixpath.dirname(part), target)) if not target.startswith("/") else target.lstrip("/")
    if result in (".", "..") or result.startswith("../"):
        raise ValueError("Visual relationship is outside the archive")
    return result


class WorksheetMarkup(NamedTuple):
    drawings: list[dict[str, Any]]
    empty_string_results: frozenset[str]
    rich_placeholders: frozenset[str]


class RichCell(NamedTuple):
    anchor_index: int
    area: tuple[int, int, int, int] | None
    placeholder: str | None


def rich_value_placeholder(cell: ET.Element) -> bool:
    """Excel substitutes an error for rich values in readers that only understand scalars."""
    return cell.get("vm", "0") != "0" and cell.get("t") == "e" and cell.findtext(f"{{{_XLSX_SS}}}v") == "#VALUE!" and cell.find(f"{{{_XLSX_SS}}}f") is None


def rich_cell_regions(sheet: ET.Element) -> Iterator[RichCell]:
    """Keep the scalar's implicit address separate from a graphic's explicit footprint."""
    merges = None
    row_tag, cell_tag = f"{{{_XLSX_SS}}}row", f"{{{_XLSX_SS}}}c"
    row, previous = 0, ""
    for index, cell in enumerate(sheet.iter(), 1):
        if cell.tag == row_tag:
            row, previous = int(cell.get("r") or row + 1), ""
        if cell.tag != cell_tag:
            continue
        address = cell.get("r")
        previous = address or ref(row, coordinate_to_tuple(previous)[1] + 1 if previous else 1)
        if cell.get("vm", "0") == "0":
            continue
        placeholder = previous if rich_value_placeholder(cell) else None
        if not address:
            yield RichCell(index, None, placeholder)
            continue
        if merges is None:
            merges = {node.attrib["ref"].partition(":")[0]: node.attrib["ref"] for node in sheet.iter(f"{{{_XLSX_SS}}}mergeCell")}
        left, top, right, bottom = range_boundaries(merges.get(address, address))
        yield RichCell(index, (top, left, bottom, right), placeholder)


def worksheet_markup(path: Path, limits: ReadLimits) -> dict[str, WorksheetMarkup]:
    """Preserve native worksheet facts lost when openpyxl reads a workbook.

    A two-cell anchor gives a cell intersection when its offsets fit the
    measured cells. Other placements that name cells get bounds: every cell
    they can reach given lower-bound cell sizes. Placements without cells stay
    explicitly unresolved on their own worksheet.
    Offsets use integer EMUs; unit-qualified lengths are unsupported.
    No archive member is extracted and no external relationship is followed.
    """
    result: dict[str, WorksheetMarkup] = {}
    count = 0
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())

        def xml(part: str) -> ET.Element:
            if part not in names:
                raise ValueError("Missing visual source part")
            content = archive.read(part)
            if b"<!DOCTYPE" in content.upper() or b"<!ENTITY" in content.upper():
                raise ValueError("Unsupported XML entity in visual source")
            try:
                return ET.fromstring(content)
            except ET.ParseError as exc:
                raise ValueError("Invalid visual source XML") from exc

        def relationships(part: str) -> dict[str, dict[str, str]]:
            source = PurePosixPath(part)
            name = str(source.parent / "_rels" / (source.name + ".rels"))
            if name not in names:
                return {}
            rels = {}
            for node in xml(name):
                identity = node.get("Id")
                if not identity or identity in rels or not node.get("Target") or not node.get("Type"):
                    raise ValueError("Invalid visual source relationship")
                rels[identity] = dict(node.attrib)
            return rels

        def related(part: str, rels: dict[str, dict[str, str]], identity: str | None, kind: str | None = None) -> str:
            relation = rels.get(identity or "")
            if relation is None or relation.get("TargetMode", "Internal") != "Internal" or (kind and not relation["Type"].endswith("/" + kind)):
                raise ValueError("Unresolved visual source relationship")
            target = _archive_target(part, relation["Target"])
            if target not in names:
                raise ValueError("Missing visual source part")
            return target

        def add(
            items: list[dict[str, Any]],
            part: str,
            index: int,
            kind: str,
            node: ET.Element,
            *,
            rels: dict[str, dict[str, str]],
            location: ET.Element | None = None,
            extents: _XlsxExtents | None = None,
            markers: tuple[dict[str, int] | None, dict[str, int] | None] | None = None,
            textbox_text: str | None = None,
        ) -> None:
            nonlocal count
            count += 1
            within(count, limits.blocks, "visual objects")
            item: dict[str, Any] = {"source": {"part": part, "anchor_index": index}, "kind": kind, "content_observed": False}
            location = node if location is None else location
            first, last = markers if markers is not None else (_xlsx_marker(location, "from"), _xlsx_marker(location, "to"))
            extent = _xlsx_extent(location) if kind == "oneCellAnchor" else None
            if first is not None:
                item["from"] = first
            if last is not None:
                item["to"] = last
            if extent is not None:
                item["extent_emu"] = extent
            item["range"] = None
            if kind == "twoCellAnchor" and first is not None and last is not None:
                measured = _xlsx_measure(first, last, extents)
                item["range"] = _xlsx_anchor_range(first, last, measured)
                if item["range"] is not None and _xlsx_has_offset(first, last):
                    item["measured_emu"] = measured
                if (
                    measured
                    and first["row"] + 1 < last["row"]
                    and 0 <= first["row_offset_emu"] <= measured["from_row"]
                    and 0 <= last["row_offset_emu"] <= measured["to_row"]
                    and _unlabelled_connector(node)
                ):
                    # These rows are strictly between the endpoints, even for a zero-width line.
                    item["connector_interior_rows"] = [first["row"] + 1, last["row"] - 1]
            if item["range"] is None and kind != "sheet_background":
                bounded = None
                if kind in _XLSX_BOUNDED_KINDS and first is not None and (last is not None or extent is not None) and extents is not None:
                    bounded = _xlsx_anchor_bounds(first, last, extent, lambda axis, cell: _xlsx_size(extents, axis, cell))
                if bounded is None:
                    item["unresolved_reason"] = "unsupported_anchor_geometry"
                else:
                    item["bounds"], item["bound_emu"] = bounded
                    item["unresolved_reason"] = "imprecise_anchor_geometry"
            if textbox_text and (item["range"] is not None or "bounds" in item):
                # The text belongs to this layer. It does not resolve any underlying or overlapping cell.
                item["textbox_text"] = textbox_text
            references = []
            for child in node.iter():
                for attribute, identity in child.attrib.items():
                    if attribute.startswith("{" + _XLSX_REL + "}") or attribute == "{urn:schemas-microsoft-com:office:office}relid":
                        relation = rels.get(identity, {})
                        if (
                            child.tag == "{http://schemas.openxmlformats.org/drawingml/2006/main}blip"
                            and attribute in {f"{{{_XLSX_REL}}}embed", f"{{{_XLSX_REL}}}link"}
                            and relation.get("Type") != _XLSX_REL + "/image"
                        ):
                            raise ValueError("Invalid visual image relationship")
                        if (
                            attribute == f"{{{_XLSX_REL}}}id"
                            and child.tag in {f"{{http://schemas.openxmlformats.org/drawingml/2006/main}}{name}" for name in ("hlinkClick", "hlinkHover")}
                            and relation.get("Type") == _XLSX_REL + "/hyperlink"
                            and relation.get("TargetMode", "Internal") in {"Internal", "External"}
                        ):
                            continue  # Navigation is not visual content; never open its target.
                        if (
                            child.tag == "{http://schemas.openxmlformats.org/drawingml/2006/main}blip"
                            and attribute == f"{{{_XLSX_REL}}}link"
                            and relation.get("Type") == _XLSX_REL + "/image"
                            and relation.get("TargetMode") == "External"
                        ):
                            # Only an embed on this same picture can supply its local pixels.
                            reference = {"relationship_id": identity, "state": "external_unavailable"}
                            if cache := child.get(f"{{{_XLSX_REL}}}embed"):
                                reference["cached_by"] = cache
                            references.append(reference)
                            continue  # Keep the unavailable source without opening or exposing its target.
                        references.append({"relationship_id": identity, "part": related(part, rels, identity)})
            if references:
                item["references"] = references
            # Literal labels are useful to inventory a sheet. They cannot establish
            # a control state, the value under the object, or the plotted values.
            frame = _drawing_object(node, "graphicFrame")
            if frame is not None and frame.find(".//{*}chart") is not None and len(references) == 1 and references[0].get("part", "").endswith(".xml"):
                chart = xml(references[0]["part"])
                within(sum(1 for _ in chart.iter()), limits.blocks, "chart XML nodes")
                if (labels := _plot_labels(chart)) is not None:
                    item["graphic_labels"] = labels
            elif kind == "control" and len(references) == 1 and references[0].get("part", "").endswith(".xml"):
                if xml(references[0]["part"]).get("objectType") in {"Radio", "CheckBox"}:
                    item["graphic_labels"] = [node.get("name", "")]
            elif not references and (labels := _shape_labels(node, textbox_text)) is not None:
                item["graphic_labels"] = labels
            items.append(item)

        workbook = "xl/workbook.xml"
        workbook_rels = relationships(workbook)
        for sheet in xml(workbook).iter(f"{{{_XLSX_SS}}}sheet"):
            sheet_part = related(workbook, workbook_rels, sheet.get(f"{{{_XLSX_REL}}}id"))
            sheet_xml, sheet_rels = xml(sheet_part), relationships(sheet_part)
            # A cached string result <v/> is distinct from an absent result or an empty numeric cache.
            empty_strings = frozenset(
                cell.attrib["r"]
                for cell in sheet_xml.iterfind(f".//{{{_XLSX_SS}}}c[@t='str']")
                if "r" in cell.attrib and cell.find(f"{{{_XLSX_SS}}}f") is not None and cell.findtext(f"{{{_XLSX_SS}}}v") == ""
            )
            items: list[dict[str, Any]] = []
            placeholders = set()
            for index, area, placeholder in rich_cell_regions(sheet_xml):
                count += 1
                within(count, limits.blocks, "visual objects")
                if placeholder:
                    placeholders.add(placeholder)
                visual: dict[str, Any] = {"source": {"part": sheet_part, "anchor_index": index}, "kind": "richValue", "content_observed": False, "range": list(area) if area else None}
                if area is None:
                    visual["unresolved_reason"] = "unsupported_anchor_geometry"
                items.append(visual)
            result[sheet.attrib["name"]] = WorksheetMarkup(items, empty_strings, frozenset(placeholders))
            extents = _xlsx_sheet_extents(sheet_xml)
            # Follow the original ZIP relationships even when openpyxl drops
            # unsupported shapes. Images/charts remain source references only.
            for drawing in sheet_xml.iter(f"{{{_XLSX_SS}}}drawing"):
                part = related(sheet_part, sheet_rels, drawing.get(f"{{{_XLSX_REL}}}id"), "drawing")
                drawing_xml, drawing_rels = xml(part), relationships(part)
                if drawing_xml.tag != f"{{{_XLSX_DRAWING}}}wsDr":
                    raise ValueError("Invalid spreadsheet drawing root")
                within(sum(1 for _ in drawing_xml.iter()), limits.blocks, "visual XML nodes")
                for index, node in enumerate(drawing_xml, 1):
                    kind = node.tag.rsplit("}", 1)[-1]
                    # Each alternate representation carries its own anchor.
                    placements = [child for child in node.iter() if child.tag.rsplit("}", 1)[-1] in _XLSX_ANCHORS] if kind == "AlternateContent" else []
                    text = _textbox_text(node) if kind in {"oneCellAnchor", "twoCellAnchor"} else None
                    for placement in placements or [node]:
                        add(items, part, index, placement.tag.rsplit("}", 1)[-1], placement, rels=drawing_rels, extents=extents, textbox_text=text)
            background = sheet_xml.find(f"{{{_XLSX_SS}}}picture")
            fallback_references = _placed_control_references(sheet_xml)
            for index, control in enumerate(sheet_xml.iter(), 1):
                kind = control.tag.rsplit("}", 1)[-1]
                if kind not in {"legacyDrawing", "control", "oleObject", "picture"} or control in fallback_references:
                    continue
                control_identity = control.get(f"{{{_XLSX_REL}}}id")
                if not control_identity:
                    raise ValueError("Missing worksheet visual relationship")
                part = related(sheet_part, sheet_rels, control_identity)
                if kind == "legacyDrawing":
                    legacy, legacy_rels = xml(part), relationships(part)
                    if legacy.tag != "xml":
                        raise ValueError("Invalid spreadsheet VML root")
                    within(sum(1 for _ in legacy.iter()), limits.blocks, "visual XML nodes")
                    # Comment popups are annotations, not cell visual content.
                    kinds = {"shape", "rect", "roundrect", "oval", "arc", "curve", "polyline", "line", "group", "image", "background"}
                    objects = (node for node in legacy.iter() if node.tag.rsplit("}", 1)[-1] in kinds)
                    for shape_index, node in enumerate(objects, 1):
                        if not any(child.get("ObjectType") == "Note" for child in node.iter()):
                            add(items, part, shape_index, "legacyDrawing", node, rels=legacy_rels, extents=extents, markers=_vml_markers(node))
                else:
                    placement = next((node for node in control.iter() if node.tag.rsplit("}", 1)[-1] == "anchor"), control)
                    add(items, sheet_part, index, "sheet_background" if control is background else kind, control, rels=sheet_rels, location=placement, extents=extents)
    return result


def _plot_labels(chart: ET.Element) -> list[str] | None:
    """A cached plot without a data table or additional drawings. Never follow series links."""
    namespace = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"
    plot = chart.find(f"{namespace}chart/{namespace}plotArea")
    if plot is None or not plot.findall(f".//{namespace}ser"):
        return None
    if any(node.tag.endswith("Chart") and node.tag not in {namespace + "lineChart", namespace + "barChart"} for node in plot):
        return None
    for node in chart.iter():
        name = node.tag.rsplit("}", 1)[-1]
        if name == "externalData":
            update = node.find(namespace + "autoUpdate")
            if update is None or update.get("val") not in {"0", "false"}:
                return None
        elif name in {"blip", "userShapes", "dTable", "pic", "fld"} or any(key.startswith("{" + _XLSX_REL + "}") for key in node.attrib):
            return None
        if name in {"numRef", "strRef"} and node.find(namespace + name[:-3] + "Cache") is None:
            return None
        if name in {"strCache", "numCache", "strLit", "numLit"}:
            count = node.find(namespace + "ptCount")
            if count is None or count.get("val") != str(len(node.findall(namespace + "pt/" + namespace + "v"))):
                return None
    labels = ["".join(part.itertext()) for part in chart.iter(_DRAWINGML + "p")]
    labels.extend(node.text for node in chart.iter(namespace + "v") if node.text and any(char.isalpha() for char in node.text))
    return labels


def _shape_labels(node: ET.Element, text: str | None) -> list[str] | None:
    if node.tag == "{urn:schemas-microsoft-com:vml}shape":
        if any(child.get("ObjectType") in {"Radio", "Checkbox"} for child in node.iter()) and not any(child.get("src") for child in node.iter()):
            return ["".join(label.itertext()) for label in node.iter("{urn:schemas-microsoft-com:vml}textbox")]
        return None
    shape = _drawing_object(node, "sp")
    if shape is None or shape.get("textlink") or shape.find(".//{*}blip") is not None:
        return None
    if text:
        return [text]
    geometry = shape.find(".//{*}prstGeom")
    if geometry is not None and geometry.get("prst") == "line" and shape.find(".//{*}txBody") is None:
        return []
    if any(prop.get("hidden") == "1" for prop in shape.iter(f"{{{_XLSX_DRAWING}}}cNvPr")):
        return ["".join(part.itertext()) for part in shape.iter(_DRAWINGML + "p")]
    return None


def _placed_control_references(sheet: ET.Element) -> set[ET.Element]:
    """An empty fallback can reference the same control already placed by its alternate."""
    mc = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
    control = f"{{{_XLSX_SS}}}control"
    relationship = f"{{{_XLSX_REL}}}id"
    duplicates: set[ET.Element] = set()
    for group in sheet.iter(mc + "AlternateContent"):
        placed = {
            (item.get("shapeId"), item.get(relationship))
            for item in group.findall(f"{mc}Choice/{control}")
            if item.get("shapeId") and item.get(relationship) and item.find(f".//{{{_XLSX_SS}}}anchor") is not None
        }
        duplicates.update(item for item in group.findall(f"{mc}Fallback/{control}") if len(item) == 0 and (item.get("shapeId"), item.get(relationship)) in placed)
    return duplicates


def _drawing_object(anchor: ET.Element, kind: str) -> ET.Element | None:
    drawing = f"{{{_XLSX_DRAWING}}}"
    objects = [node for node in anchor if node.tag not in {drawing + "from", drawing + "to", drawing + "clientData", drawing + "ext"}]
    return objects[0] if len(objects) == 1 and objects[0].tag == drawing + kind else None


def _textbox_text(anchor: ET.Element) -> str | None:
    """Preserve literal text runs and line breaks in a single, directly anchored text box."""
    drawing = f"{{{_XLSX_DRAWING}}}"
    shape = _drawing_object(anchor, "sp")
    if shape is None or shape.get("textlink"):
        return None
    props = shape.find(f"{drawing}nvSpPr/{drawing}cNvSpPr")
    identity = shape.find(f"{drawing}nvSpPr/{drawing}cNvPr")
    if props is None or props.get("txBox") not in {"1", "true"} or identity is None or identity.get("hidden") in {"1", "true"}:
        return None
    paragraphs = []
    for paragraph in shape.iterfind(f"{drawing}txBody/{_DRAWINGML}p"):
        parts = []
        for run in paragraph:
            if run.tag == _DRAWINGML + "r":
                parts.append(run.findtext(_DRAWINGML + "t", ""))
            elif run.tag == _DRAWINGML + "br":
                parts.append("\n")
            elif run.tag not in {_DRAWINGML + "pPr", _DRAWINGML + "endParaRPr"}:
                # A field may have a stale display cache. Dropping it would splice its neighbours together.
                return None
        paragraphs.append("".join(parts))
    text = "\n".join(paragraphs)
    return text if text.strip() else None


def _unlabelled_connector(anchor: ET.Element) -> bool:
    drawing = f"{{{_XLSX_DRAWING}}}"
    connector = _drawing_object(anchor, "cxnSp")
    if connector is None:
        return False
    geometry = connector.find(f"{drawing}spPr/{{*}}prstGeom")
    if geometry is None or geometry.get("prst") not in _CONNECTOR_GEOMETRIES:
        return False
    return not any((text.text or "").strip() for text in connector.iterfind(".//{*}t")) and connector.find(".//{*}blip") is None


def _xlsx_marker(anchor: ET.Element, name: str) -> dict[str, int] | None:
    markers = [node for node in anchor if node.tag.rsplit("}", 1)[-1] == name]
    if not markers:
        return None
    if len(markers) != 1:
        raise ValueError("Duplicate visual anchor marker")
    marker = markers[0]
    values = {node.tag.rsplit("}", 1)[-1]: node.text for node in marker}
    if len(marker) != 4 or set(values) != {"row", "col", "rowOff", "colOff"}:
        raise ValueError("Incomplete visual anchor marker")
    try:
        row, column, row_offset, column_offset = (int(values[key] or "") for key in ("row", "col", "rowOff", "colOff"))
    except ValueError as exc:
        raise ValueError("Invalid visual anchor marker") from exc
    if not (0 <= row < 1048576 and 0 <= column < 16384 and _XLSX_COORDINATE_MIN <= row_offset <= _XLSX_COORDINATE_MAX and _XLSX_COORDINATE_MIN <= column_offset <= _XLSX_COORDINATE_MAX):
        raise ValueError("Invalid visual anchor marker")
    return {"row": row + 1, "column": column + 1, "row_offset_emu": row_offset, "column_offset_emu": column_offset}


def _xlsx_sheet_extents(sheet: ET.Element) -> _XlsxExtents:
    """Stored row heights and column widths in EMU: explicit rows, default row, explicit columns, default column.

    A width counts characters of the workbook's default font. Its digit width is
    not stored, so the narrowest common one gives a lower bound: an offset that
    fits this extent fits the real cell, and an unmeasured size stays zero.
    """
    node = f"{{{_XLSX_SS}}}"
    defaults = next(sheet.iter(node + "sheetFormatPr"), None)
    attributes = defaults.attrib if defaults is not None else {}
    default_row = 0 if attributes.get("zeroHeight") in {"1", "true"} else _xlsx_emu(attributes.get("defaultRowHeight"), _XLSX_EMU_PER_POINT)
    default_column = _xlsx_emu(attributes.get("defaultColWidth") or attributes.get("baseColWidth", "8"), _XLSX_EMU_PER_CHARACTER)
    rows = {}
    for row in sheet.iter(node + "row"):
        if row.get("r", "").isdigit() and (row.get("ht") or row.get("hidden")):
            hidden = row.get("hidden") in {"1", "true"}
            rows[int(row.attrib["r"])] = 0 if hidden else _xlsx_emu(row.get("ht"), _XLSX_EMU_PER_POINT) or default_row
    columns = []
    for column in sheet.iter(node + "col"):
        first, last = column.get("min", ""), column.get("max", "")
        if first.isdigit() and last.isdigit():
            hidden = column.get("hidden") in {"1", "true"}
            columns.append((int(first), int(last), 0 if hidden else _xlsx_emu(column.get("width"), _XLSX_EMU_PER_CHARACTER)))
    return rows, default_row, columns, default_column


def _xlsx_emu(value: str | None, unit: int) -> int:
    try:
        return max(0, int(float(value or 0) * unit))
    except (ValueError, OverflowError):
        return 0


def _xlsx_size(extents: _XlsxExtents, axis: str, number: int) -> int:
    rows, default_row, columns, default_column = extents
    if axis == "row":
        return rows.get(number, default_row)
    return next((width for start, end, width in columns if start <= number <= end), default_column)


def _xlsx_measure(first: dict[str, int], last: dict[str, int], extents: _XlsxExtents | None) -> dict[str, int] | None:
    if extents is None:
        return None
    return {
        "from_row": _xlsx_size(extents, "row", first["row"]),
        "from_column": _xlsx_size(extents, "column", first["column"]),
        "to_row": _xlsx_size(extents, "row", last["row"]),
        "to_column": _xlsx_size(extents, "column", last["column"]),
    }


def _xlsx_extent(anchor: ET.Element) -> dict[str, int] | None:
    nodes = [node for node in anchor if node.tag.rsplit("}", 1)[-1] == "ext"]
    if len(nodes) != 1:
        return None
    try:
        width, height = int(nodes[0].get("cx", "")), int(nodes[0].get("cy", ""))
    except ValueError as exc:
        raise ValueError("Invalid visual anchor extent") from exc
    if not (0 <= width <= _XLSX_COORDINATE_MAX and 0 <= height <= _XLSX_COORDINATE_MAX):
        raise ValueError("Invalid visual anchor extent")
    return {"row": height, "column": width}


def _vml_markers(shape: ET.Element) -> tuple[dict[str, int] | None, dict[str, int] | None]:
    """VML x:Anchor: left column, offset, top row, offset, right column, offset, bottom row, offset (zero-based cells, pixels)."""
    anchors = [node for node in shape.iter(f"{{{_VML}}}Anchor")]
    if len(anchors) != 1:
        return None, None
    try:
        values = [int(value) for value in (anchors[0].text or "").split(",")]
    except ValueError as exc:
        raise ValueError("Invalid VML anchor") from exc
    if len(values) != 8 or any(value < 0 for value in values) or max(values[0], values[4]) >= _XLSX_LIMITS["column"] or max(values[2], values[6]) >= _XLSX_LIMITS["row"]:
        raise ValueError("Invalid VML anchor")

    def marker(column: int, column_offset: int, row: int, row_offset: int) -> dict[str, int]:
        return {"row": row + 1, "column": column + 1, "row_offset_emu": row_offset * _EMU_PER_PIXEL, "column_offset_emu": column_offset * _EMU_PER_PIXEL}

    return marker(*values[:4]), marker(*values[4:])


def _xlsx_endpoint_bounds(cell: int, offset: int, size_of: Callable[[int], int], limit: int) -> tuple[int, int, list[int]]:
    """Bound a native endpoint by walking measured cell sizes in the offset's direction."""
    if offset == 0:
        # At a boundary, coverage starts in this cell or ends in the previous cell.
        return cell, max(1, cell - 1), []
    forward = offset > 0
    near = cell if forward else max(1, cell - 1)
    edge = limit if forward else 1
    step = 1 if forward else -1
    remaining = abs(offset)
    sizes: list[int] = []
    far = edge
    for current in range(near, edge + step, step):
        if len(sizes) == _XLSX_REACH_CELLS:
            break
        size = size_of(current)
        sizes.append(size)
        if size == 0:
            break  # Unmeasured. Keep the sheet edge on this side.
        if remaining <= size:
            far = current
            break
        remaining -= size
    return min(near, far), max(near, far), sizes


def _xlsx_anchor_bounds(first: dict[str, int], last: dict[str, int] | None, extent: dict[str, int] | None, size_of: Callable[[str, int], int]) -> tuple[list[int], dict[str, list[int]]]:
    """Bound the object between its two endpoints, or between its origin and its extent."""
    region: dict[str, tuple[int, int]] = {}
    walked: dict[str, list[int]] = {}
    for axis in ("row", "column"):
        offset = f"{axis}_offset_emu"
        start, start_offset = first[axis], first[offset]
        end, end_offset = (last[axis], last[offset]) if last is not None else (start, start_offset + extent[axis])  # type: ignore[index]
        size = functools.partial(size_of, axis)
        start_low, start_high, start_sizes = _xlsx_endpoint_bounds(start, start_offset, size, _XLSX_LIMITS[axis])
        end_low, end_high, end_sizes = _xlsx_endpoint_bounds(end, end_offset, size, _XLSX_LIMITS[axis])
        low, high = min(start_low, end_low), max(start_high, end_high)
        # A zero-size object exactly on a boundary touches both adjoining cells.
        region[axis] = min(low, high), max(low, high)
        walked[axis] = start_sizes + end_sizes
    return [region["row"][0], region["column"][0], region["row"][1], region["column"][1]], walked


def _xlsx_has_offset(first: dict[str, int], last: dict[str, int]) -> bool:
    return any(marker[offset] != 0 for marker in (first, last) for offset in ("row_offset_emu", "column_offset_emu"))


def _xlsx_offsets_fit(first: dict[str, int], last: dict[str, int], measured: dict[str, int]) -> bool:
    pairs = (
        (first["row_offset_emu"], measured["from_row"]),
        (first["column_offset_emu"], measured["from_column"]),
        (last["row_offset_emu"], measured["to_row"]),
        (last["column_offset_emu"], measured["to_column"]),
    )
    return all(0 <= offset <= extent for offset, extent in pairs)


def _xlsx_anchor_range(first: dict[str, int], last: dict[str, int], measured: dict[str, int] | None = None) -> list[int] | None:
    # An offset can cross its cell, so its nominal cell is only a navigation
    # hint until the offset is shown to fit inside the measured cell.
    has_offset = _xlsx_has_offset(first, last)
    if has_offset and (measured is None or not _xlsx_offsets_fit(first, last, measured)):
        return None
    if any(last[name] < first[name] for name in ("row", "column")):
        if has_offset:
            return None
        raise ValueError("Reversed visual anchor")
    ends = []
    for name, offset in (("row", "row_offset_emu"), ("column", "column_offset_emu")):
        if last[name] == first[name] and last[offset] <= first[offset]:
            return None  # Native line shapes can have a zero-width or zero-height box.
        # A zero-offset endpoint is the next cell boundary, not part of that cell.
        ends.append(last[name] if last[offset] else last[name] - 1)
    return [first["row"], first["column"], *ends]
