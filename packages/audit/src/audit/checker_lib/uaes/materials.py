"""UAES U04 clause checks."""

from __future__ import annotations

import posixpath
import re
import zipfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from xml.etree import ElementTree

import fitz
from documents.files.printed import printed_blocks, printed_table, printed_text, printed_text_blocks
from documents.original import Original
from documents.pdf import PdfSpec

from audit.checker_lib.uaes.diagnostic_sites import cell_site, examined_range, native_pdf_locator, readable_text
from audit.checker_lib.uaes.resources import DATE_HEAD, PREPARED, REVISION_HEAD, SIGN_PHRASES, VERSION_FIELD, drawing_for_materials
from audit.checker_lib.uaes.resources.material_list import DOCUMENT, PART_NUMBER, SIGNATURES
from audit.checker_lib.uaes.tables import TableFacts, open_tables, required_section, sheet_extent
from audit.checker_lib.uaes.visual import transcribe_field
from audit.contracts import AuditInput, EvidenceSource, GroupContextInput
from audit.engine.rule_engine import ReadAbort, RuleContext, Sheet, Table
from audit.engine.rule_engine.context import unable
from audit.engine.rule_engine.contracts import RuleResource
from audit.models import ModelObservation, NormalizedBox, PdfPage
from audit.tools.batch import original_name, unidentified_files, version_of
from audit.tools.compare import compact
from audit.tools.label_binding import bind_label
from audit.tools.read import evidence_source
from audit.tools.scan_transcription import TRANSCRIBED
from audit.tools.visual import read_visual_fields


def placeholder(value: str) -> bool:
    from audit.checker_lib.uaes.identity import pair_identity

    return not pair_identity(value) or bool(re.search(r"x{3,}", value, re.I))


def drawing_anchors(path: str, title: str) -> list[tuple[int, int, int, int]] | None:
    """(first row, first column, last row, last column), 1-based, of every placed graphic/OLE object on an .xlsx sheet; None for other formats or unlocated objects."""
    if not path.lower().endswith((".xlsx", ".xlsm")):
        return None
    ns = {
        "m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
        "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
        "p": "http://schemas.openxmlformats.org/package/2006/relationships",
        "x": "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing",
        "mc": "http://schemas.openxmlformats.org/markup-compatibility/2006",
        "ve": "urn:schemas-microsoft-com:office:excel",
    }

    def target(base: str, rels: str, rid: str) -> str:
        for relation in ElementTree.fromstring(archive.read(rels)).findall("p:Relationship", ns):
            if relation.get("Id") == rid:
                location = relation.get("Target", "")
                return location.lstrip("/") if location.startswith("/") else posixpath.normpath(posixpath.join(posixpath.dirname(base), location))
        raise KeyError(rid)

    def marker_pair(node: ElementTree.Element) -> tuple[int, int, int, int] | None:
        start = next((c for c in node if c.tag.rsplit("}", 1)[-1] == "from"), None)
        if start is None:
            return None
        end_node = next((c for c in node if c.tag.rsplit("}", 1)[-1] == "to"), None)
        end = end_node if end_node is not None else start

        def xy(el: ElementTree.Element) -> tuple[int, int]:
            vals = {c.tag.rsplit("}", 1)[-1]: int(c.text or 0) for c in el if c.tag.rsplit("}", 1)[-1] in {"row", "col"}}
            return vals.get("row", 0) + 1, vals.get("col", 0) + 1

        r1, c1 = xy(start)
        r2, c2 = xy(end)
        return (min(r1, r2), min(c1, c2), max(r1, r2), max(c1, c2))

    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        rid = next((sheet.get(f"{{{ns['r']}}}id") for sheet in workbook.iterfind("m:sheets/m:sheet", ns) if sheet.get("name") == title), None)
        if rid is None:
            return None
        part = target("xl/workbook.xml", "xl/_rels/workbook.xml.rels", rid)
        sheet_xml = ElementTree.fromstring(archive.read(part))
        rels = posixpath.join(posixpath.dirname(part), "_rels", posixpath.basename(part) + ".rels")
        anchors: list[tuple[int, int, int, int]] = []

        for drawing in sheet_xml.findall("m:drawing", ns):
            drawing_part = target(part, rels, drawing.get(f"{{{ns['r']}}}id", ""))
            for top in ElementTree.fromstring(archive.read(drawing_part)):
                local = top.tag.rsplit("}", 1)[-1]
                if local == "AlternateContent":
                    choice = top.find("mc:Choice", ns)
                    fallback = top.find("mc:Fallback", ns)
                    branch = choice if choice is not None and len(choice) else fallback
                    items = list(branch) if branch is not None else []
                else:
                    items = [top]
                for item in items:
                    box = marker_pair(item)
                    if box is None:
                        # An absolute anchor has no cell position: nothing can be excluded.
                        return None
                    anchors.append(box)

        ole_shapes: set[str] = set()
        unlocated_ole_shapes: set[str] = set()
        fallback_oles: set[ElementTree.Element] = set()
        for alt in sheet_xml.iter(f"{{{ns['mc']}}}AlternateContent"):
            placed = {ole.get("shapeId") for ole in alt.findall("mc:Choice/m:oleObject", ns) if ole.get("shapeId") and any(n.tag.rsplit("}", 1)[-1] == "anchor" for n in ole.iter())}
            fallback_oles.update(ole for ole in alt.findall("mc:Fallback/m:oleObject", ns) if ole.get("shapeId") in placed)
        for ole in sheet_xml.iter(f"{{{ns['m']}}}oleObject"):
            if ole in fallback_oles:
                continue
            sid = (ole.get("shapeId") or "").rsplit("_s", 1)[-1]
            anchor_el = next((n for n in ole.iter() if n.tag.rsplit("}", 1)[-1] == "anchor"), None)
            box = marker_pair(anchor_el) if anchor_el is not None else None
            if box is not None:
                anchors.append(box)
                if sid:
                    ole_shapes.add(sid)
            elif sid:
                unlocated_ole_shapes.add(sid)
            else:
                return None

        for legacy in sheet_xml.findall("m:legacyDrawing", ns):
            if rels not in names:
                continue
            vml_part = target(part, rels, legacy.get(f"{{{ns['r']}}}id", ""))
            vml_xml = ElementTree.fromstring(archive.read(vml_part))
            for shape in vml_xml.iter():
                if shape.tag.rsplit("}", 1)[-1] not in {"shape", "image", "rect", "roundrect", "group"}:
                    continue
                if any(c.get("ObjectType") == "Note" for c in shape.iter()):
                    continue
                raw_id = shape.get("{urn:schemas-microsoft-com:office:office}spid") or shape.get("id") or ""
                sid = raw_id.rsplit("_s", 1)[-1] if "_s" in raw_id else raw_id
                if sid and sid in ole_shapes:
                    continue
                has_img = any(c.tag.rsplit("}", 1)[-1] == "imagedata" for c in shape.iter())
                if not has_img and not (sid and sid in unlocated_ole_shapes):
                    continue
                anchor_text = next((n.text for n in shape.iter(f"{{{ns['ve']}}}Anchor") if n.text), None)
                if not anchor_text:
                    return None
                nums = [p.strip() for p in anchor_text.split(",")]
                if len(nums) != 8 or not all(p.isdigit() for p in nums):
                    return None
                c1, _dx1, r1, _dy1, c2, _dx2, r2, _dy2 = (int(p) for p in nums)
                anchors.append((min(r1, r2) + 1, min(c1, c2) + 1, max(r1, r2) + 1, max(c1, c2) + 1))
                if sid:
                    unlocated_ole_shapes.discard(sid)

        if unlocated_ole_shapes:
            return None
        return anchors


def covers(anchors: list[tuple[int, int, int, int]], rows: tuple[int, int], columns: tuple[int, int]) -> bool:
    return any(top <= rows[1] and bottom >= rows[0] and left <= columns[1] and right >= columns[0] for top, left, bottom, right in anchors)


def cell_text(cell: Any) -> str:
    """A cell's comparable text, without counting it as read."""
    return compact(cell.ws.cell(cell.row_index, cell.col_index).value)


# MSL:4: words that mark an outsourced process, and in-house marks.
OUTSOURCED = ("外协", "委外", "外委", "外购", "外包")


IN_HOUSE = ("自制", "厂内", "内制")


FLOW_STEP = ("过程描述", "operationdescription", "工序描述", "工序名称", "processdescription")


def label_contains(text: str, spellings: tuple[str, ...]) -> bool:
    return any(compact(spelling) in text for spelling in spellings)


def sign_key(text: str, prefix: str = "") -> str:
    """The sign-off name a label writes: its Chinese (less `prefix`), else a whole English phrase ("Made by"), never a
    word inside a sentence."""
    text = compact(text)
    bare = re.sub(r"[\W_a-z0-9]+", "", text)
    bare = re.sub(prefix, "", bare) if prefix else bare
    return PREPARED.get(bare, bare) if bare else SIGN_PHRASES.get(re.sub(r"[^a-z]+", "", text), "")


def signer_label(text: str, names: tuple[str, ...]) -> str | None:
    """A sign-off label cell: the name alone, optionally with 人/者 and English, never a sentence that mentions it."""
    bare = sign_key(text.partition(":")[0])
    for name in names:
        if bare in {compact(name), compact(name) + "人", compact(name) + "者"}:
            return name
    return None


def _signer_candidate(value: object) -> bool:
    """Only exclude clear non-signers here. A candidate still needs confirmation on the original."""
    text = compact(value)
    if not text or placeholder(text) or text in {"姓名", "签名", "签字"} or re.fullmatch(r"(?:待|未)会?签[字名]?", text):
        return False
    role = text.removeprefix("uaes").removesuffix("签字").removesuffix("工程师")
    return role not in {"", "ne", "sqd", "sqe", "sqd/sqe", "供应商负责"}


def revision_head(texts: Iterable[str]) -> bool:
    """A revision record's head row: a revision column and, in another cell, a date column. Values are not column heads."""
    labels = [text for text in map(compact, texts) if text and len(text) <= 30 and not re.search(r"\d", text)]
    dated = any(re.search(DATE_HEAD, text) for text in labels)
    revised = any(re.search(REVISION_HEAD, text) and not re.search(f"{DATE_HEAD}|{VERSION_FIELD}", text) for text in labels)
    return dated and revised


def revision_cells(cells: Iterable[Any]) -> set[tuple[int, int]]:
    """(row, column) of each revision record on a sheet: its head row and the rows directly below, across the head's
    columns, up to the first row with nothing there. Its 编制/作成/Made by columns name revisers, not sign-offs."""
    rows: dict[int, list[Any]] = {}
    for cell in cells:
        rows.setdefault(cell.row_index, []).append(cell)
    area: set[tuple[int, int]] = set()
    for head in sorted(rows):
        if not revision_head(cell_text(cell) for cell in rows[head]):
            continue
        left, right = min(cell.col_index for cell in rows[head]), max(cell.col_index for cell in rows[head])
        row = head
        while within := [cell for cell in rows.get(row, ()) if left <= cell.col_index <= right]:
            area.update((cell.row_index, cell.col_index) for cell in within)
            row += 1
    return area


# Only layout whitespace is discarded in a written identity; no case, punctuation or suffix correction.
def layout_id(value: str) -> str:
    return "".join(value.split())


DRAWING_TITLE = {"图纸", "零件图", "工程图", "drawing", "partdrawing", "engineeringdrawing"}


PARTS_TITLE = {"零件清单", "partslist", "零件清单partslist"}


TITLE = {
    "number": {"图号", "dwgno.", "dwgno", "drawingno.", "drawingno", "drawingnumber"},
    "part_number": {"零件号", "物料编号", "零件编号", "partnumber", "partno", "partno."},
    "name": {"名称", "零件名称", "designation", "partname"},
    "project": {"项目", "项目编号", "uaes项目编号", "project", "projectno.", "projectnumber"},
    "status": {"图纸状态", "drawingstatus"},
}


# 名称/Designation names the part only in the title block (product owner, 2026-12-04). A parts-list column head on the
# same line as these names a component instead.
_PARTS_COLUMNS = {"数量", "qty", "quantity", "序号", "位置", "index/po", "pos", "pos.", "单位", "unit"}


def _parts_column(box: Any, lines: list) -> bool:
    return any(compact(text) in _PARTS_COLUMNS and abs(other.y0 - box.y0) <= box.height for other, text in lines)


def title_key(label: Any) -> str | None:
    key = compact(label).replace("/", "")
    return next((field for field, names in TITLE.items() if key in names or any(key in {cn + en, en + cn} for cn in names if re.search(r"[\u3400-\u9fff]", cn) for en in names if en.isascii())), None)


def pdf_field(lines, labels, *, numbers=False, obscured=()):
    """Only an inline labelled value or a single adjacent/below value of that label; never a full-text match."""
    found = {}
    for box, text in lines:
        parts = re.split("[:：]", text, maxsplit=1)
        if compact(parts[0]) not in labels and TITLE.get(title_key(parts[0])) != labels:
            continue
        if len(parts) == 2 and parts[1].strip():
            candidates = [(box, parts[1].strip())]
        else:
            candidates = [
                (b, v)
                for b, v in lines
                if (box.y1 <= b.y0 < box.y1 + 1.9 * box.height and abs((b.x0 + b.x1) / 2 - (box.x0 + box.x1) / 2) <= max(5, box.width / 2)) and compact(v) not in labels and not title_key(v)
            ]
        if numbers and len(parts) < 2:
            candidates = [(b, v) for b, v in candidates if re.fullmatch(r"[\w. /\-]+", v, re.ASCII) and re.search(r"\d", v)]
        if len(candidates) == 1:
            b, v = candidates[0]
            if not any(mask.intersects(box | b) for mask in obscured):
                found[tuple(b)] = (b, v)
    return list(found.values())


MM = 72 / 25.4


# The bottom-right corner read: a 180 mm title block with its revision rows, and margin.
CORNER = (300 * MM, 120 * MM)


# Pages read per original; each costs at most two image requests (one when the first sees no drawing number).
PAGES = 6


class TitleField(ModelObservation):
    label: str
    value: str
    bbox: NormalizedBox


class DrawingTitle(ModelObservation):
    kind: Literal["drawing", "unknown"]
    number: TitleField | None
    part_number: TitleField | None
    name: TitleField | None
    project: TitleField | None
    status: TitleField | None


PROMPT = (
    "这是一份原件页面右下角的局部图像。只转写，不判断。"
    "图中有工程图标题栏（印有图号或 DWG No. 等栏目的表格）时 kind 填 drawing，否则填 unknown。"
    "逐栏查看这个标题栏，分别转写本图的图号（number）、零件号或物料编号（part_number，与图号独立，不互相代填）、名称（name）、项目或项目编号（project）、图纸状态（status）："
    "label 照印刷原样抄该栏的标签文字；value 照原样抄该栏填写的内容，保留大小写、字符间的空格分组、后缀和中英文完整名称，不补字、不改字；"
    "bbox 是该栏（标签连同内容）在本图像中的位置，按从左上到右下的[x0,y0,x1,y1]千分坐标。"
    "不转写首次用于、相关图号、所属图纸、零件清单行、材料、订货规范等其他栏。标题栏里确实没有某一栏才填 null；有该栏但内容看不清时，label 照抄、value 填空字符串。不推断。"
)


def corner(page: Any) -> fitz.Rect:
    rect = page.rect
    return fitz.Rect(max(rect.x0, rect.x1 - CORNER[0]), max(rect.y0, rect.y1 - CORNER[1]), rect.x1, rect.y1)


def _key(field: str, value: str) -> str:
    return layout_id(value) if field == "number" else " ".join(value.split())


def _observed(raw: DrawingTitle) -> tuple[bool, dict[str, TitleField], set[str]]:
    """Bind each value to its own printed label. A printed but unread field still exists."""
    found, printed = {}, set()
    for field in TITLE:  # noqa: F402
        record: TitleField | None = getattr(raw, field)
        if record is None or title_key(record.label) != field:
            continue
        printed.add(field)
        value = record.value.strip()
        x0, y0, x1, y1 = record.bbox
        if not value or min(x1 - x0, y1 - y0) < 5 or (x1 - x0) * (y1 - y0) >= 900_000:
            continue
        # A drawing number is letters and digits in layout groups; a label or a sentence in its place is not one.
        if field == "number" and not (re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ./\-]*", value.strip()) and re.search(r"\d", value)):
            continue
        found[field] = record
    return raw.kind == "drawing", found, printed


def title_block(read_image, page: Any, where: str, cites: list, version: str) -> dict[str, Any]:
    """The drawing number, designation, project and status two observations of the title block agree on; each kept
    field's place goes to `cites`."""
    from documents.ocr.observation import ocr_observation_scope

    area = corner(page)
    zoom = min(4.0, 2400 / max(area.width, area.height))
    image = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), clip=area).tobytes("png")
    seen = []
    for number in (1, 2):
        with ocr_observation_scope(number):
            reading = read_image(
                image,
                PROMPT,
                DrawingTitle,
                f"{where}的标题栏",
                location=PdfPage(page=page.number + 1, region=tuple(area)),
                version=version,
                output_correction="按原图重新核对每栏位置和字段。缺栏填 null。已见的栏目只填 label、value 和本图内左上至右下的四个千分坐标 bbox。",
            )
            seen.append(_observed(reading))
        if not ({"number", "part_number"} & seen[0][1].keys()):
            return {"kind": "unknown", "where": f"{where}（标题栏未读出图号）"}
    (drawing_1, first, printed_1), (drawing_2, second, printed_2) = seen
    # A part field either observation saw keeps the identity in that field, even when it was not read alike twice.
    record: dict[str, Any] = {"kind": "unknown", "where": where, "part_field": "part_number" in printed_1 | printed_2}
    for field in TITLE:  # noqa: F402
        if field not in first or field not in second:
            continue
        label, value, other = first[field].label.strip(), first[field].value.strip(), second[field].value.strip()
        a, b = first[field].bbox, second[field].bbox
        if _key(field, value) != _key(field, other):
            if field == "number":
                return {"kind": "unknown", "where": f"{where}（两次读取的图号不一致：{value}、{other}）"}
            continue
        # The model's boxes are coarse and vary between observations; the place cited covers both, inside the read corner.
        x0, y0, x1, y1 = min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])
        bbox = [round(area.x0 + x0 * area.width / 1000, 2), round(area.y0 + y0 * area.height / 1000, 2), round(area.x0 + x1 * area.width / 1000, 2), round(area.y0 + y1 * area.height / 1000, 2)]
        record[field] = value
        location = native_pdf_locator(page, bbox)
        if location["kind"] == "pdf_region":
            location.update(read_region=[round(v, 2) for v in area], engine="ocr_llm", observations=2)
        cites.append(({**location, "fact": f"drawing_title_{field}"}, f"{label}：{value}", True))
    if not ({"number", "part_number"} & record.keys()):
        record["where"] = f"{where}（第二次读取未读出图号）"
    elif drawing_1 and drawing_2:
        record["kind"] = "drawing"
    return record


def _page(read_image, item: Any, page: Any, cites: list) -> dict[str, Any]:
    where = f"{original_name(item)} 第{page.number + 1}页"
    # Only upright visible strings, not oblique watermarks crossing the form's cells.
    obscured: list[fitz.Rect] = []
    lines = [
        (fitz.Rect(span["bbox"]), span["text"].strip())
        for block in printed_blocks(page, obscured=obscured)
        for line in block.get("lines", [])
        if line["dir"][0] > 0.99
        for span in line["spans"]
        if span["text"].strip()
    ]

    def cite(box: Any, label: str, value: str) -> None:
        cites.append(({**native_pdf_locator(page, [round(v, 2) for v in box]), "fact": label}, value, False))

    # An expressly titled parts-list form is not a drawing, even when it names one in its header.
    top = [(box, text) for box, text in lines if box.y0 < page.rect.height * 0.3]
    heading = next(((box, text) for box, text in top if compact(text) in PARTS_TITLE), None)
    if heading and any(compact(text) in {"所属图纸", "related-drawing", "序号", "index/po"} for _, text in lines):
        cite(heading[0], "单据标题", heading[1])
        return {"kind": "parts_list", "where": where}
    # A page without a text layer is a scan, not read from an image; a rotated page's places are not verified.
    if not lines or page.rotation or any(fitz.Rect(image["bbox"]).get_area() >= 0.9 * page.rect.get_area() for image in page.get_image_info()):
        return {"kind": "unknown", "where": f"{where}（无可用文字层或页面已旋转，未读）"}
    # A title block in the text layer: an explicit drawing heading or a scale and sheet/version grid, with labelled fields.
    title = [(box, text) for box, text in lines if title_key(re.split("[:：]", text, maxsplit=1)[0]) != "name" or not _parts_column(box, lines)]
    values = {field: pdf_field(title if field == "name" else lines, labels, numbers=field == "number", obscured=obscured) for field, labels in TITLE.items()}
    headings = {compact(text) for _, text in lines}
    layout = bool(headings & DRAWING_TITLE or headings & {"scale", "比例"} and headings & {"版本", "version", "sheet", "页次"})
    if layout and (values["number"] or values["part_number"]) and len(values["name"]) == 1:
        # Any printed part label keeps the identity in that field, whether or not its value could be bound.
        printed = any(title_key(re.split("[:：]", text, maxsplit=1)[0]) == "part_number" for _, text in lines)
        record: dict[str, Any] = {"kind": "drawing", "where": where, "part_field": printed}
        for field, found in values.items():
            if len(found) == 1:
                box, value = found[0]
                record[field] = value
                cite(box, field, value)
        return record
    return title_block(read_image, page, where, cites, version_of(item))


def drawing_part(record: dict[str, Any]) -> tuple[str | None, str]:
    """(the material number one drawing page states, the field it was read from); None when it is not read."""
    from audit.checker_lib.uaes.identity import drawing_parts

    part_field = bool(record.get("part_field") or record.get("part_number"))
    numbers = drawing_parts([record.get("part_number")], [record.get("number")], part_field=part_field)
    field = "标题栏物料编号/零件号" if part_field else "标题栏图号（标题栏没有物料编号/零件号栏）"
    return (next(iter(numbers)) if len(numbers) == 1 else None), field


def drawing_identity(pages: list[dict[str, Any]]) -> tuple[str, set[str], str, str]:
    """(kind, its material number, where, from which field) of one original by its first drawing page: "drawing" when
    that page states the number, "parts_list" for a titled parts list throughout, else "open"."""
    drawn = [page for page in pages if page["kind"] == "drawing"]
    if drawn:
        number, field = drawing_part(drawn[0])
        return ("drawing" if number else "open"), {number} if number else set(), drawn[0]["where"], field
    if pages and all(page["kind"] == "parts_list" for page in pages):
        return "parts_list", set(), pages[0]["where"], ""
    return "open", set(), "、".join(page["where"] for page in pages), ""


def drawing_pages(item: Any, *, read_image, witness, cache: dict, limit: int = PAGES, until_drawing: bool = False, located_roles: bool = False) -> list[dict[str, Any]]:
    """Each page of a same-round original, up to `limit`: {"kind": "drawing" | "parts_list" | "unknown", "where", number, name, ...}.

    Only a PDF is read here; any other original is unknown. Pages past the limit are unknown, not read. A page is read
    once per agent; every call cites what was read on it, since each clause carries its own evidence."""
    path = Path(str(item.file_url))
    if path.suffix.lower() != ".pdf":
        return [{"kind": "unknown", "where": original_name(item)}]
    found = []
    with fitz.open(str(path)) as document:
        for page in document:
            if page.number >= min(limit, PAGES):
                found.append({"kind": "unknown", "where": f"{original_name(item)} 第{page.number + 1}页（超出读取页数上限，未读）"})
                continue
            key = (version_of(item), page.number)
            if key not in cache:
                cites: list = []
                cache[key] = (_page(read_image, item, page, cites), cites)
            record, cites = cache[key]
            for locator, value, visual in cites:
                witness(locator, value, version_of(item), visual=visual)
            if located_roles:
                roles = {loc["fact"].removeprefix("drawing_title_"): evidence_source(version_of(item), loc, value, visual=visual) for loc, value, visual in cites if "fact" in loc}
                record = {**record, "sites": roles}
            found.append(record)
            if until_drawing and record["kind"] == "drawing":
                break
    return found or [{"kind": "unknown", "where": original_name(item)}]


def stated_identity(path: str) -> dict[str, list[tuple[str, dict[str, Any]]]]:
    """The part numbers and projects an original writes after its own labels (TITLE "part_number", "project"), each
    with its place: the label's inline value or the cell right of it; in a PDF, the inline value or the next line of
    the label's block. A part number counts only as a whole written atom (identity.labelled_number)."""
    from audit.checker_lib.uaes.identity import labelled_number, pair_identity

    found: dict[str, list[tuple[str, dict[str, Any]]]] = {"part_number": [], "project": []}

    def take(label: str, value: Any, place: dict[str, Any]) -> None:
        field = title_key(label)
        if field == "part_number":
            found[field].extend((number, place) for number in sorted(labelled_number(value)))
        elif field == "project" and pair_identity(value):
            found[field].append((" ".join(str(value).split()), place))

    suffix = Path(path).suffix.lower()
    if suffix == ".pdf":
        with fitz.open(path) as document:
            for page in document:
                obscured: list[fitz.Rect] = []
                for *bounds, block, _number, _kind in printed_text_blocks(page, obscured=obscured):
                    if any(rect.intersects(bounds) for rect in obscured):
                        continue
                    lines = block.splitlines()
                    for n, line in enumerate(lines):
                        label, _, inline = line.replace("：", ":").partition(":")
                        following = lines[n + 1].strip() if n + 1 < len(lines) else ""
                        value = inline.strip() or ("" if ":" in following.replace("：", ":") or title_key(following) else following)
                        if title_key(label):
                            take(label, value, native_pdf_locator(page, [round(v, 2) for v in bounds]))
    elif suffix in {".xlsx", ".xlsm", ".xls"}:
        from audit.engine.rule_engine.excel_ops import DefaultExcelOps
        from audit.tools.read import native_workbook

        ops = DefaultExcelOps()
        with native_workbook(path) as book:
            for sheet in book.worksheets:
                for r, c in ops.iter_filled_cell_positions(sheet, row_min=1, row_max=sheet.max_row, col_min=1, col_max=sheet.max_column):
                    cell = sheet.cell(r, c)
                    # Bilingual labels often print a colon after each language ("Part Number\n零件号:").
                    label, _, inline = re.sub(r"[:：]\s*\n", "\n", str(cell.value or "").strip()).replace("：", ":").partition(":")
                    if not title_key(label):
                        continue
                    source = cell
                    if not inline.strip():
                        merge = ops.get_detailed_merge_info(sheet, r, c)
                        source = sheet.cell(r, (merge.max_col if merge else c) + 1)
                    take(label, inline.strip() or source.value, {"kind": "xlsx_cell", "sheet": sheet.title, "cell": source.coordinate})
    return found


def untyped_drawings(batch: GroupContextInput | None, own: str, *, read_image, witness, cache: dict, known_tables: frozenset[str] = frozenset()) -> tuple[list[tuple[AuditInput, list]], list[str]]:
    """Same-round originals of no recognised type (a comparison file included) that are drawings, as PCE:6 finds them:
    one whose page shows a drawing title block is a drawing, a titled parts list throughout is not; the places of any
    other one stay listed as unresolved, since it cannot be ruled out as a drawing."""
    drawings = []
    unresolved: list[str] = []
    for item in unidentified_files(batch, own):
        if item.audit_id in known_tables:
            continue
        try:
            pages = drawing_pages(item, read_image=read_image, witness=witness, cache=cache, until_drawing=True, located_roles=True)
        except ReadAbort as stop:
            if not stop.unread:
                raise
            pages = [{"kind": "unknown", "where": stop.message}]
        kinds = {page["kind"] for page in pages}
        if "drawing" in kinds:
            drawings.append((item, pages))
        elif kinds != {"parts_list"}:
            unresolved.extend(page["where"] for page in pages if page["kind"] == "unknown")
    return drawings, unresolved


def own_drawings(items: list[Any], original: str, *, read_image, witness, version: str, cache: dict) -> tuple[list[Any], list[str]]:
    """Of the same-round drawings `items`, those that may be drawings of the part `original` (a path) is about, and
    what each other one states.

    Product owner, 2026-12-04, as for PCE:6: a titled parts list is no drawing; a drawing whose material number
    (drawing_part: the title block's 物料编号/零件号 field, without that field its 图号) is not the part number the
    original writes is another part's; one of this round is of the same project unless both write one project and the
    two differ (identity.other_project). A drawing whose identity is not read stays; an original that writes no
    single part number excludes no drawing for its number."""
    from audit.checker_lib.uaes.identity import other_project

    if not items:
        return [], []
    stated = stated_identity(original)
    parts = {value for value, _ in stated["part_number"]}
    part = next(iter(parts)) if len(parts) == 1 else None
    projects = [value for value, _ in stated["project"]]
    kept: list[Any] = []
    excluded: list[str] = []
    for item in items:
        try:
            pages = drawing_pages(item, read_image=read_image, witness=witness, cache=cache, until_drawing=True, located_roles=True)
        except ReadAbort as stop:
            if not stop.unread:
                raise
            kept.append(item)
            continue
        kind, numbers, _where, field = drawing_identity(pages)
        first = next((page for page in pages if page["kind"] == "drawing"), {})
        if kind == "parts_list":
            excluded.append(f"《{original_name(item)}》是零件清单，不是图纸")
        elif kind == "drawing" and part and layout_id(part) not in numbers:
            excluded.append(f"《{original_name(item)}》{field}{'、'.join(sorted(numbers))}，与本文件零件号{part}不同，不是本零件的图纸")
        elif first.get("project") and other_project(projects, [first["project"]]):
            excluded.append(f"《{original_name(item)}》项目{first['project']}与本文件项目{projects[0]}不同")
        else:
            kept.append(item)
    if excluded:
        for value, place in stated["part_number"] + stated["project"]:
            witness(place, value, version)
    return kept, excluded


_AMBIGUOUS = {"", "-", "—", "/", "na", "n/a", "待定", "见附件", "待补"}


_MATERIAL = {
    "材料名称和材料牌号",
    "材料牌号",
    "原材料牌号",
    "原材料名称",
    "材料名称",
    "材料名称和牌号",
    "gradecode",
    "materialgrade",
    "materialname",
    "materialnameandgradecode",
    "rawmaterialname",
    "corematerialgrade",
    "corematerialname",
    *(f"{role}{label}" for role in ("核心原材料", "主体材料", "基体材料", "配方辅料", "辅料") for label in ("名称", "牌号")),
}


_OPERATION = ("零件/部件名称", "部件名称", "子零件名称", "工序名称", "外购项名称", "外协工序", "外协项目", "componentname", "operationname")


_MARK = {"y", "yes", "是", "✓", "√", "★", "●", "☑", "x", "1"}


_SUPPLY = (*OUTSOURCED, "subcontract", "outsourced", "purchased")


_LOCAL = (*IN_HOUSE, "homemade", "in-house")


_SOURCE = (*_SUPPLY, *_LOCAL, "部件状态", "加工方式", "来源", "sourcing", "processstatus")


_CORE = ("核心原材料", "主体材料", "基体材料", "corematerial")


_AUX = ("配方辅料", "辅料", "添加剂")


_MATERIAL_NODE = re.compile(r"^(核心原材料|主体材料|基体材料|金属嵌件|嵌件|原材料|原料|材料牌号|配方辅料|辅料)(?:进料检验|入库|进料|检验)?\s*[:：]\s*(.+)$")


# A metal insert in a plastic body is also a core material of the part (MSL:4).
_INSERT = ("金属嵌件",)


_GRADE = re.compile(r"[A-Za-z0-9][-A-Za-z0-9.()]*")


_STEP = (*FLOW_STEP, "工序名", "processname", "operationname")


@lru_cache(maxsize=512)
def _column_words(value):
    # The complete label in each printed language. “材料牌号备注” is not a grade column.
    return {compact(v) for v in re.findall(r"[A-Za-z]+(?:[ .\-/]+[A-Za-z]+)*|[\u3400-\u9fff]+(?:[/／][\u3400-\u9fff]+)*", str(value))}


def _is_column(head, names):
    return not _column_words(head).isdisjoint(names)


def _flow_header(value):
    label = compact(value)
    for word in sorted(_STEP, key=len, reverse=True):
        label = label.replace(compact(word), "")
    return label != compact(value) and not label.strip("/／（）():")


def _labels(head, names):
    return any(compact(key) in compact(head) for key in names)


@dataclass(frozen=True)
class Entry:
    kind: str
    text: str
    where: str
    # Optional flow process names can cover a list item without asserting that every operation is outsourced.
    # None: a material was read but its core/auxiliary role is not established.
    required: bool | None
    core: bool | None = None
    source: EvidenceSource | None = None

    def keys(self):
        value = self.text.strip()
        if compact(value) in _AMBIGUOUS or value in {"原材料", "原料", "材料", "材料牌号", "外协", "委外", "外购", "外协工序"}:
            return set()
        # Explicitly printed aliases, not a global synonym list or arbitrary fragments of an item number.
        pair = re.fullmatch(r"(.+?)\s*[（(]\s*(?:简称|又称|别名|亦称|aka)\s*[:：]?\s*([^()（）]+)[)）]", value, re.I)
        names = [pair[1].strip(), pair[2].strip()] if pair else [value]
        keys = set(names)
        if self.kind == "材料":
            for name in names:
                # A material's written Chinese name followed by its complete grade (e.g. 黄铜 H62).
                # Keep the entire grade, including any suffix. Never split a grade at a hyphen or case-fold it.
                grade = re.fullmatch(r"[\u3400-\u9fff ]+\s+([^\s]+)", name)
                if grade and _GRADE.fullmatch(grade[1]) and re.search(r"\d", grade[1]):
                    keys.add(grade[1])
        return keys


def _entries(kind, text, where, required=True, *, core=None):
    # 顿号 enumerates distinct obligations, not aliases; slash has no universal meaning in a designation.
    return [Entry(kind, value.strip(), where, required, core) for value in re.split(r"[、；;]", text) if value.strip()]


def _sourcing(cells):
    """Read only sourcing/status cells, not vendor names, country-of-origin fields or prose elsewhere."""
    roles = set()
    for head, value in cells:
        if _is_column(head, _SOURCE):
            lit = compact(value)
            if lit in {compact(key) for key in _SUPPLY} or (lit in _MARK and _is_column(head, _SUPPLY)):
                roles.add("外协")
            if lit in {compact(key) for key in _LOCAL} or (lit in _MARK and _is_column(head, _LOCAL)):
                roles.add("自制")
    return roles


def _list_columns(headers):
    # Absence of an entire category is only established when its fields were actually read.
    known = set()
    if any(_is_column(h, _MATERIAL) for h in headers):
        known.add("材料")
    if any(_is_column(h, _OPERATION) for h in headers) and any(_is_column(h, _SOURCE) for h in headers):
        known.add("外协项")
    return known


def _list_row(cells, where, own):
    # Where a grade and a material name are printed separately, the more specific grade must trace,
    # not merely a common material family. Multiple grade cells remain separate obligations.
    entries = _material_fields(cells, where, listed=True)
    roles = _sourcing(cells)
    names = [v for h, v in cells if _is_column(h, _OPERATION)]
    if any(_is_column(h, ("外协工序", "外协项目", "外购项名称")) for h, _ in cells):
        roles.add("外协")
    if "外协" not in roles:
        if names and not roles:
            raise unable(f"清单{where}有部件或工序名称，但不能从该行确认内制或外协。")
        # A listed formulation auxiliary not marked 外购/外协/委外 needs no flow node (MSL:4).
        return [replace(entry, required=False) if entry.core is False else entry for entry in entries]
    component_ids = [v for h, v in cells if _labels(h, ("分部件零件号", "子件号", "componentnumber"))]
    if len(roles) > 1:
        if own and component_ids and all(own == num for num in component_ids):
            return entries  # The listed assembly itself, not an external operation.
        raise unable(f"清单{where}同时标为外协和自制，不能确认外协对象。")
    if not names and not entries:
        raise unable(f"清单{where}有外协标识但缺少可识别的名称。")
    for name in names:
        entries.extend(_entries("外协项", name, where))
    return entries


def _list_entries(agent, ctx, sheet, known):
    section = required_section(sheet, "材料清单区")
    serial = section.column("材料序号")
    header, start = section.resolved.header_row, serial.data_start_row
    height, width = sheet_extent(sheet)
    heads = {col: " ".join(dict.fromkeys(str(sheet.cell(r, col).value() or "") for r in range(header, start))) for col in range(1, width + 1)}
    known.intersection_update(_list_columns(heads.values()))
    try:
        own = agent.field_value(ctx, sheet, "零件号", PART_NUMBER)
    except ReadAbort:
        own = ""  # A missing top-level number never exempts an operation.
    # A blank/mis-merged serial cell cannot hide a material or an outsourced operation.
    # Only enter the body above the explicitly labelled signature block; templates can have lookups below it.
    body = {row.row_index for row in section.rows("材料序号")}
    filled = sheet.scan_non_empty(row_min=start, row_max=height, col_min=1, col_max=width)
    footer = min((c.row_index for c in filled if compact(re.split("[:：]", str(c.value()), maxsplit=1)[0]) in {compact(v) for v in SIGNATURES}), default=height + 1)
    for c in filled:
        if c.row_index < footer and c.row_index not in body and _is_column(heads[c.col_index], (*_MATERIAL, *_OPERATION)) and not _is_column(c.value(), (*_MATERIAL, *_OPERATION)):
            agent.tables.cite(sheet, c.row_index, c.col_index)
            raise unable(f"清单{sheet.title}第{c.row_index}行有材料或工序内容但未能归入记录，不能判已核全。")
    agent.list_scopes.append(examined_range(agent.tables, sheet, header, 1, max(body | {start - 1}), width))
    entries = []
    for i in sorted(body):
        values = [(c, head, str(v).strip()) for c, head in heads.items() if (v := sheet.cell(i, c).value()) is not None and str(v).strip()]
        if not any(c != serial.header_col for c, _, _ in values):
            continue
        for c, head, _ in values:
            if _is_column(head, (*_MATERIAL, *_OPERATION, *_SOURCE)):
                agent.tables.cite(sheet, i, c)
        facts = _list_row([(h, v) for _, h, v in values], f"{sheet.title} 第{i}行", own)
        if facts:
            site = examined_range(agent.tables, sheet, i, 1, i, width)
            entries.extend(replace(entry, source=site) for entry in facts)
    return entries


def _material_fields(cells, where, *, listed):
    fields = [(head, value) for head, value in cells if _is_column(head, _MATERIAL)]
    # Retain all material fields with different core/aux scopes. Prefer a grade to its name within the same scope.
    found = []
    for core in (True, False, None):
        scoped = [(h, v) for h, v in fields if (True if _labels(h, _CORE) else False if _labels(h, _AUX) else None) is core]
        grades = [(h, v) for h, v in scoped if _labels(h, ("牌号", "grade"))]
        for _, val in grades or scoped:
            found.extend(_entries("材料", val, where, True if listed else core, core=core))
    return found


def _flow_row(cells, where):
    """A node, and only the named columns of that node. Never join unrelated rows or arbitrary PDF text."""
    descriptions = [v for h, v in cells if _flow_header(h)]
    roles = _sourcing(cells)
    found = []
    material_fields = _material_fields(cells, where, listed=False)
    for desc in descriptions:
        if compact(desc) == "进料检验" and not material_fields:
            found.append(Entry("未具名进料检验", desc, where, False))
            continue
        if material := _MATERIAL_NODE.fullmatch(desc):
            kind, name = material.groups()
            found.extend(_entries("材料", name, where, False if kind in _AUX else True if kind in (*_CORE, *_INSERT) else None))
            continue
        # A sourcing qualification is meaningful only as a label on this operation, never as a word in prose.
        mode = re.fullmatch(r"(外协|委外|外委|外购|外包|自制|厂内|内制)\s*[:：]\s*(.+)|(.+?)\s*[（(](外协|委外|外委|外购|外包|自制|厂内|内制)[)）]", desc)
        local_roles = set(roles)
        if mode:
            part = mode[1] or mode[4]
            local_roles.add("自制" if part in IN_HOUSE else "外协")
            desc = mode[2] or mode[3]
        if len(local_roles) > 1:
            raise unable(f"流程图{where}的自制／外协标识相互冲突。")
        if "自制" not in local_roles:
            # An unmarked operation of a listed kind (表面处理, 热处理, 电镀…) is required in the list only when the
            # flow chart shows it is outsourced, e.g. by its own name (外协加工, 焊接外委).
            found.extend(_entries("外协项", desc, where, "外协" in local_roles or any(word in desc for word in OUTSOURCED)))
    if roles and not descriptions:
        raise unable(f"流程图{where}有来源标识，但无法定位该工序名称。")
    found.extend(material_fields)
    return found


def _pdf_entries(agent, item, read_row: Callable, known=None):
    """Only native table rows can certify the location on an original PDF. Free text is not a flow node."""
    import fitz

    def serial_label(value):
        return compact(value).rstrip(".") in {"序号", "序号no", "no", "itemno", "number"}

    def is_header(row):
        return any(_flow_header(v) for v in row) if known is None else any(serial_label(v) for v in row) and bool(_list_columns(row))

    entries: list[Entry] = []
    version = str((item.file_metadata or {}).get("file_version_id") or item.audit_id)
    # Scanned pages are read from the readable copy, where the vision model's transcription is the text layer.
    with fitz.open(agent.tables.readable_path(item)) as doc:
        for page in doc:
            seen = False
            transcribed = agent.tables.transcribed_page(version, page.number + 1) is not None
            if printed_text(page).strip() and not any(abs(fitz.Rect(img["bbox"]) & page.rect) >= 0.8 * abs(page.rect) for img in page.get_image_info()):
                for table in page.find_tables().tables:
                    rows = printed_table(page, table)
                    header = next((i for i, row in enumerate(rows) if is_header(row)), None)
                    if header is None:
                        continue
                    seen = True
                    if known is not None:
                        locator = native_pdf_locator(page, None if transcribed else table.bbox)
                        scope_source = evidence_source(version, locator, "", visual=transcribed)
                        agent.tables.reads.include((scope_source,))
                        agent.list_scopes.append(scope_source)
                        known.intersection_update(_list_columns(rows[header]))
                    required = [i for i, h in enumerate(rows[header]) if (known is not None and serial_label(h)) or _flow_header(h) or _is_column(h, (*_MATERIAL, *_OPERATION, *_SOURCE))]
                    for i in range(header + 1, len(rows)):
                        if any(table.rows[i].cells[j] and rows[i][j] is None for j in required):
                            raise unable(f"{original_name(item)}第{page.number + 1}页表格第{i + 1}行的追溯字段被遮挡，无法核实。")
                        cells = [(h, val.strip()) for h, val in zip(rows[header], rows[i], strict=True) if h and val and val.strip()]
                        if known is not None and not any(serial_label(h) for h, _ in cells):
                            if any(_labels(h, (*_MATERIAL, *_OPERATION)) for h, _ in cells):
                                raise unable(f"{original_name(item)}第{page.number + 1}页有无法归行的材料或外协项。")
                            continue
                        where = f"{original_name(item)} 第{page.number + 1}页表格第{i + 1}行"
                        facts = read_row(cells, where)
                        if facts:
                            locator = native_pdf_locator(page, None if transcribed else table.rows[i].bbox)
                            site = evidence_source(version, locator, "；".join(v for _, v in cells), visual=transcribed)
                            agent.tables.reads.include((site,))
                            entries.extend(replace(entry, source=site) for entry in facts)
                        for c, (head, val) in enumerate(zip(rows[header], rows[i], strict=True)):
                            bbox = table.rows[i].cells[c]
                            if bbox and val and (_flow_header(head) or _is_column(head, (*_MATERIAL, *_OPERATION, *_SOURCE))):
                                locator = native_pdf_locator(page, None if transcribed else bbox)
                                agent.tables.reads.record(locator, f"{TRANSCRIBED}{val}" if transcribed else val, version, visual=transcribed)
            if not seen:
                raise unable(f"{original_name(item)}第{page.number + 1}页未能把文字定位到原件表行，不能判已核全。")
    return entries


def flow_text_absent(item: Any) -> bool:
    """A PDF of no recognised type whose text layer never names a process flow is not a flow chart (its content decides).
    A page without text proves nothing."""
    if Path(str(item.file_url)).suffix.lower() != ".pdf":
        return False
    with fitz.open(str(item.file_url)) as doc:
        obscured: list[fitz.Rect] = []
        pages = [printed_text(page, obscured=obscured) for page in doc]
    if obscured or not pages or any(not text.strip() for text in pages):
        return False
    return not any(re.search(r"流程|flow", text, re.I) for text in pages)


_HAN = re.compile(r"[\u3400-\u9fff]")


ACTIVE = {"在用", "有效", "现行", "active", "current"}


INACTIVE = {"作废", "失效", "已作废", "已替代", "obsolete", "superseded", "withdrawn", "inactive"}


def complete_designations(value: str) -> tuple[set[str], bool]:
    """Only two complete printed language variants; no substring, semantic or token matching."""
    value = value.strip()
    if not _HAN.search(value) or not re.search("[A-Za-z]", value):
        return {value}, True
    splits = list(re.finditer(r"\s*(?:[\r\n]+|/|／|\||｜)\s*", value))
    pairs = [(value[: m.start()], value[m.end() :]) for m in splits]
    if m := re.fullmatch(r"(.+?)\s*[(（]([^()（）]+)[)）]", value):
        pairs.append((m.group(1), m.group(2)))
    if not pairs:
        # Plain side-by-side text can also have an unambiguous language boundary.
        for m in re.finditer(r"(?<=[\u3400-\u9fff])\s+(?=[A-Za-z])|(?<=[A-Za-z])\s+(?=[\u3400-\u9fff])", value):
            left, right = value[: m.start()], value[m.end() :]
            if not re.search("[A-Za-z]", left if _HAN.search(left) else right):
                pairs.append((left, right))
    # Permit a mixed model code in the Chinese name, but never carve a suffix out of an English title.
    variants = {
        (left.strip(), right.strip())
        for left, right in pairs
        if left.strip()
        and right.strip()
        and bool(_HAN.search(left)) != bool(_HAN.search(right))
        and re.search("[A-Za-z]", right if _HAN.search(left) else left)
        and not any(sep in (right if _HAN.search(left) else left) for sep in ("\n", "｜", "|"))
    }
    if len(variants) == 1:
        return {value, *next(iter(variants))}, True
    return {value}, False


@contextmanager
def read_material_list(doc: Original, batch: GroupContextInput, *, resource: RuleResource, layouts: tuple[PdfSpec, ...]) -> Iterator[MaterialList]:
    with open_tables(doc, resource, layouts, ("材料清单",)) as tables:
        yield MaterialList(doc, batch, tables)


@dataclass
class MaterialList:
    doc: Original
    batch: GroupContextInput
    tables: TableFacts
    drawing_cache: dict = field(default_factory=dict)
    list_scopes: list[EvidenceSource | None] = field(default_factory=list)

    def trace_records(self, ctx):
        known = {"外协项", "材料"}
        if Path(str(self.doc.path)).suffix.lower() == ".pdf":
            records = _pdf_entries(self, self.batch.by_audit_id[self.doc.file_version_id], lambda cells, where: _list_row(cells, where, ""), known)
        else:
            records = [entry for sheet in self.lists(ctx) for entry in _list_entries(self, ctx, sheet, known)]
        return records, known

    def signature_lines(self, sheet: Sheet, cells, roles: tuple[str, ...]) -> dict[str, list[EvidenceSource]]:
        """Recover individual printed labels when a PDF table stores several signers in one box."""
        lines: dict[str, list[EvidenceSource]] = {}
        if self.doc.path.suffix.lower() != ".pdf":
            return lines
        labels = {compact(role): role for role in roles}
        for cell in cells:
            text = compact(cell.value())
            if sum(label in text for label in labels) < 2:
                continue
            area, _ = self.tables.pdf_cell(sheet.ws, cell.row_index, cell.col_index)
            if not area:
                continue
            number, bounds = area
            with fitz.open(self.doc.path) as pdf:
                page = pdf[number - 1]
                for block in printed_blocks(page, bounds):
                    for line in block.get("lines", ()):
                        printed = "".join(span["text"] for span in line["spans"]).strip()
                        label = re.split(r"[:：]", printed, maxsplit=1)[0]
                        if role := labels.get(compact(label)):
                            site = self.tables.reads.record(native_pdf_locator(page, line["bbox"]), printed)
                            lines.setdefault(role, []).append(site)
        return lines

    def visual_observation(self, fields):
        reading, error = read_visual_fields(self.batch.by_audit_id[self.doc.file_version_id], fields, native=False)
        self.tables.reads.include(reading.sources)
        if error:
            raise error
        if not reading.sources:
            raise unable("签署没有可定位的原件依据，需人工复核。")
        return reading

    def lists(self, ctx: RuleContext) -> list[Sheet]:
        sheets = Table(ctx).find_sheets("材料清单")
        if not sheets:
            if ctx.workbook is None or self.tables.unread_pages(self.doc):
                raise unable("PDF原件未能读出表格，检查程序未能读取材料及分供方清单，需人工复核。")
            raise unable("检查程序未能找到“材料及分供方清单”工作表，需人工复核。")
        return sheets

    def labels(self, sheet: Sheet, aliases: tuple[str, ...]) -> list:
        wanted = {compact(alias) for alias in aliases}
        rows, columns = sheet_extent(sheet)
        return [cell for cell in sheet.scan_non_empty(row_min=1, row_max=rows, col_min=1, col_max=columns) if compact(cell.value()) in wanted]

    def beside(self, ctx: RuleContext, sheet: Sheet, aliases: tuple[str, ...]) -> list:
        """The cell right after each label (past the label's merged area): where the template puts its value."""
        found = []
        for label in self.labels(sheet, aliases):
            merged = ctx.ops.get_detailed_merge_info(sheet.ws, label.row_index, label.col_index)
            found.append(sheet.cell(label.row_index, (merged.max_col if merged else label.col_index) + 1))
        return found

    def field_value(self, ctx: RuleContext, sheet: Sheet, name: str, aliases: tuple[str, ...]) -> str:
        cells = self.beside(ctx, sheet, aliases)
        if len(cells) != 1:
            raise unable(f"“{sheet.title}”中{'未能定位' if not cells else '有多处'}“{name}”字段，检查程序未能读取，需人工复核。")
        return str(cells[0].value() or "").strip()

    def pictures(self, sheet: Sheet) -> list[tuple[int, int, int, int]] | None:
        """Objects drawn on the original sheet; None when the original's drawings cannot be read (xls, PDF)."""
        if sheet.ws.parent is not self.tables.scope.workbook:
            return None
        return drawing_anchors(str(self.doc.path), sheet.title)

    @staticmethod
    def leaf_label(labels: list[str]) -> str:
        return "/".join(re.split(r"\s{2,}|\n|　", label.strip())[0] for label in labels)

    def header_area(self, sheet: Sheet, header_row: int) -> list:
        return [cell for cell in self.cells_of(sheet, 1, header_row - 1)]

    def first_field_row(self, sheet: Sheet, top: list, header_row: int) -> int:
        """Exclude a separate form-title strip only when its sole graphic fits the blank box beside the title."""
        if not sheet.ctx.ops or self.doc.path.suffix.lower() not in {".xlsx", ".xlsm"}:
            return 1
        merge = sheet.ctx.ops.get_detailed_merge_info
        box = merge(sheet.ws, 1, 1)
        if not box or box.max_row + 1 >= header_row:
            return 1
        titles = [cell for cell in top if cell.row_index <= box.max_row]
        if len(titles) != 1 or titles[0].row_index != 1 or titles[0].col_index != box.max_col + 1:
            return 1
        title = merge(sheet.ws, 1, titles[0].col_index)
        words = compact(titles[0].value())
        if not title or title.max_row < box.max_row or not any(re.fullmatch(re.escape(key) + r"[a-z&/-]*", words) for key in DOCUMENT[0][0].include_keywords):
            return 1
        images = [anchor for anchor in self.pictures(sheet) or () if anchor[0] <= box.max_row]
        if len(images) != 1 or images[0][2] > box.max_row or images[0][3] > box.max_col:
            return 1
        return box.max_row + 1 if readable_text(self.doc, sheet.title, 1, box.max_row) else 1

    def cells_of(self, sheet: Sheet, first: int, last: int) -> list:
        _rows, columns = sheet_extent(sheet)
        if last < first:
            return []
        return sheet.scan_non_empty(row_min=first, row_max=last, col_min=1, col_max=columns)

    def sign_line(self, sheet: Sheet, label: Any, pictures: Any, right: int, *, printed_role: str | None = None) -> tuple[bool, tuple[int, int]]:
        """Locate possible signing marks without claiming that any of them is a signature."""
        merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, label.row_index, label.col_index)
        rows = (merged.min_row, merged.max_row) if merged else (label.row_index, label.row_index)
        start = (merged.max_col if merged else label.col_index) + 1
        if pictures is None or covers(pictures, rows, (label.col_index, right)):
            return True, rows
        if printed_role and (binding := bind_label(label.value(), (printed_role, printed_role.removesuffix("签字")))) and _signer_candidate(binding.inline):
            return True, rows
        cells = (sheet.cell(row, column) for row in range(rows[0], rows[1] + 1) for column in range(start, right + 1))
        return any(_signer_candidate(cell.value()) for cell in cells), rows

    def identity_fields(self, ctx: RuleContext, item: Any) -> list[dict]:
        """A PDF drawing's identity from its own title block; a workbook's from its cells.

        Keep the original's own identity distinct from related drawings, BOM rows and order specifications."""
        path = Path(str(item.file_url))
        if path.suffix.lower() == ".pdf":
            return drawing_pages(item, read_image=transcribe_field, witness=self.tables.reads.record, cache=self.drawing_cache, located_roles=True)
        if path.suffix.lower() in {".xls", ".xlsx", ".xlsm"}:
            found = []
            with self.tables.reading(item, drawing_for_materials.PDF_SPECS):
                for ws in ctx.workbook.worksheets:
                    sheet = Sheet(ctx, ws)
                    rows, width = sheet_extent(sheet)
                    cells = sheet.scan_non_empty(row_min=1, row_max=rows, col_min=1, col_max=width)
                    fields: dict[Any, Any] = {}
                    printed: set[str] = set()
                    anchors = {}
                    kind = "unknown"
                    for cell in cells:
                        value = str(cell.value() or "").strip()
                        if compact(value) in PARTS_TITLE:
                            kind = "parts_list"
                        elif compact(value) in DRAWING_TITLE and kind == "unknown":
                            kind = "drawing"
                        field = title_key(value)
                        if not field:
                            continue
                        printed.add(field)
                        merged = ctx.ops.get_detailed_merge_info(ws, cell.row_index, cell.col_index)
                        col = (merged.max_col if merged else cell.col_index) + 1
                        if col <= width:
                            raw: Any = str(sheet.cell(cell.row_index, col).value() or "").strip()
                            if raw and not title_key(raw):
                                fields.setdefault(field, set()).add(raw)
                                anchors[field, raw] = (cell.row_index, col)
                    if kind == "drawing" and not ({"number", "part_number"} & fields.keys()):
                        kind = "unknown"
                    bound = {k: next(iter(v)) for k, v in fields.items() if len(v) == 1}
                    roles = {role: cell_site(self.tables, sheet, *anchors[role, val]) for role, val in bound.items()}
                    found.append({"kind": kind, "where": f"{original_name(item)}!{ws.title}", "part_field": "part_number" in printed, "sites": roles, **bound})
            return found or [{"kind": "unknown", "where": original_name(item)}]
        return [{"kind": "unknown", "where": original_name(item)}]

    def flow_parts(self, ctx, item) -> tuple[EvidenceSource, ...]:
        """Cite every labelled value, including blanks. A later field cannot fill a blank number."""
        if Path(str(item.file_url)).suffix.lower() not in {".xls", ".xlsx", ".xlsm"}:
            return ()
        found = []
        with self.tables.reading(item, drawing_for_materials.PDF_SPECS):
            for ws in ctx.workbook.worksheets:
                sheet = Sheet(ctx, ws)
                rows, cols = sheet_extent(sheet)
                for cell in sheet.scan_non_empty(row_min=1, row_max=rows, col_min=1, col_max=cols):
                    label = re.sub(r"[\W_]+", "", cell_text(cell))
                    if label not in {"零件号", "partnumber", "partno", "partnumber零件号", "零件号partnumber", "partno零件号", "零件号partno"}:
                        continue
                    merged = ctx.ops.get_detailed_merge_info(ws, cell.row_index, cell.col_index)
                    found.append(self.tables.cite(sheet, cell.row_index, (merged.max_col if merged else cell.col_index) + 1))
        return tuple(found)

    def flow_entries(self, ctx, item):
        if Path(str(item.file_url)).suffix.lower() == ".pdf":
            return _pdf_entries(self, item, _flow_row)

        facts = []
        seen = False
        with self.tables.reading(item, drawing_for_materials.PDF_SPECS):
            for ws in ctx.workbook.worksheets:
                sheet = Sheet(ctx, ws)
                rows, cols = sheet_extent(sheet)
                heads = [c for c in sheet.scan_non_empty(row_min=1, row_max=rows, col_min=1, col_max=cols) if _flow_header(c.value())]
                for h in sorted({c.row_index for c in heads}):
                    seen = True
                    labels = [str(sheet.cell(h, c).value() or "") for c in range(1, cols + 1)]
                    end = min((c.row_index for c in heads if c.row_index > h), default=rows + 1)
                    for i in range(h + 1, end):
                        cells = [(label, str(val).strip()) for c, label in enumerate(labels, 1) if label and (val := sheet.cell(i, c).value()) is not None and str(val).strip()]
                        entries = _flow_row(cells, f"{original_name(item)}!{ws.title} 第{i}行")
                        if entries:
                            site = examined_range(self.tables, sheet, i, 1, i, cols)
                            facts.extend(replace(entry, source=site) for entry in entries)
                            for col, label in enumerate(labels, 1):
                                if (_flow_header(label) or _is_column(label, (*_MATERIAL, *_SOURCE))) and sheet.cell(i, col).has_data():
                                    self.tables.cite(sheet, i, col)
        if not seen:
            raise unable(f"流程图{original_name(item)}未读到可定位的工序列，不能判已核全。")
        return facts
