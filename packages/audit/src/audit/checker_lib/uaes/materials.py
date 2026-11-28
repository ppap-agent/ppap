"""UAES U04 clause checks."""

from __future__ import annotations

import hashlib
import posixpath
import re
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import fitz

from audit.checker_lib.excel_agent import rule
from audit.checker_lib.uaes.excel import Place, UaesExcelAgent, compact
from audit.checker_lib.uaes.resources import combine, drawing_for_materials
from audit.checker_lib.uaes.resources import materials as resources
from audit.engine.rule_engine import Decision, GuardStop, RuleContext, Sheet, Table


def _identity(value: Any) -> str:
    """A part number or project as written, without spaces or case; a spreadsheet number keeps no trailing .0."""
    return re.sub(r"^(\d+)\.0+$", r"\1", compact(value))


def _names(text: str) -> set[str]:
    """The identities a cell or text line writes: the whole text and each part after a label colon.

    Identities match exactly: "加工壳体" is not "机加工壳体", "F01R10Y776" is not "F01R10Y77601"."""
    return {_identity(part) for part in [text, *re.split(r"[:：]", text)[1:]]} - {""}


def _placeholder(value: str) -> bool:
    from audit.checker_lib.uaes.identity import pair_identity

    return not pair_identity(value) or bool(re.search(r"x{3,}", value, re.I))


@dataclass
class Related:
    """Same-round originals that may be the document a clause names: typed as it, or of no recognised type."""

    items: list = field(default_factory=list)

    @property
    def missing(self) -> bool:
        return not self.items

    @property
    def names(self) -> list[str]:
        return [str((item.file_metadata or {}).get("original_filename") or Path(str(item.file_url)).name) for item in self.items]


def related_by_content(agent: UaesExcelAgent, terms: tuple[str, ...]) -> Related:
    """Other originals of this round typed as `terms`, plus those whose type was not recognised (their content decides)."""
    from audit.checker_lib.uaes.native import _kind_matches

    group = agent.group_context
    if group is None:
        return Related()
    for kind in group.unavailable_files.values():
        if not kind or _kind_matches(kind, terms):
            raise OSError("本轮有已提供但无法读取的关联资料，不能完成本项核对。")
    own = agent.audit_file.audit_id
    typed = {item.audit_id for items in group.by_doc_type.values() for item in items}
    found = {item.audit_id: item for kind, items in group.by_doc_type.items() if _kind_matches(kind, terms) for item in items if item.audit_id != own}
    found |= {item.audit_id: item for item in group.by_audit_id.values() if item.audit_id != own and item.audit_id not in typed}
    return Related(list(found.values()))


def drawing_anchors(path: str, title: str) -> list[tuple[int, int, int, int]] | None:
    """(first row, first column, last row, last column), 1-based, of every DrawingML object on an .xlsx sheet; None for other formats."""
    if not path.lower().endswith((".xlsx", ".xlsm")):
        return None
    ns = {
        "m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
        "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
        "p": "http://schemas.openxmlformats.org/package/2006/relationships",
        "x": "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing",
    }

    def target(base: str, rels: str, rid: str) -> str:
        for relation in ElementTree.fromstring(archive.read(rels)).findall("p:Relationship", ns):
            if relation.get("Id") == rid:
                location = relation.get("Target", "")
                return location.lstrip("/") if location.startswith("/") else posixpath.normpath(posixpath.join(posixpath.dirname(base), location))
        raise KeyError(rid)

    with zipfile.ZipFile(path) as archive:
        workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        rid = next((sheet.get(f"{{{ns['r']}}}id") for sheet in workbook.iterfind("m:sheets/m:sheet", ns) if sheet.get("name") == title), None)
        if rid is None:
            return None
        part = target("xl/workbook.xml", "xl/_rels/workbook.xml.rels", rid)
        drawing = ElementTree.fromstring(archive.read(part)).find("m:drawing", ns)
        if drawing is None:
            return []
        rels = posixpath.join(posixpath.dirname(part), "_rels", posixpath.basename(part) + ".rels")
        drawing_part = target(part, rels, drawing.get(f"{{{ns['r']}}}id", ""))
        anchors = []
        for anchor in ElementTree.fromstring(archive.read(drawing_part)):
            start, end = anchor.find("x:from", ns), anchor.find("x:to", ns)
            if start is None:
                # An absolute anchor has no cell position: nothing can be excluded.
                return None
            first = (int(start.findtext("x:row", "0", ns)) + 1, int(start.findtext("x:col", "0", ns)) + 1)
            last = (int(end.findtext("x:row", "0", ns)) + 1, int(end.findtext("x:col", "0", ns)) + 1) if end is not None else first
            anchors.append((first[0], first[1], last[0], last[1]))
        return anchors


def _covers(anchors: list[tuple[int, int, int, int]], rows: tuple[int, int], columns: tuple[int, int]) -> bool:
    return any(top <= rows[1] and bottom >= rows[0] and left <= columns[1] and right >= columns[0] for top, left, bottom, right in anchors)


def cell_text(cell: Any) -> str:
    """A cell's comparable text, without counting it as read."""
    return compact(cell.ws.cell(cell.row_index, cell.col_index).value)


def unable(message: str) -> GuardStop:
    return GuardStop(Decision.UNABLE, message)


def original_name(item: Any) -> str:
    return str((getattr(item, "file_metadata", None) or {}).get("original_filename") or Path(str(item.file_url)).name)


_DRAWING = ("图纸", "drawing")


_FLOW = ("过程流程图", "PFD")


# MSL:1 names these header fields and record fields; each is found by any of its spellings.
# A spelling is read from a header label; "字段缺失" is a field none of whose spellings is a label.
HEADER_REQUIRED = {
    "总成零件号": ("总成零件号", "零件号", "PartNo"),
    "零件名称": ("零件名称", "PartName"),
    "一级供应商名称及代码": ("一级供应商", "供应商名称", "供应商代码", "SupplierName", "SupplierCode"),
    "填表日期": ("填表日期", "日期", "Date"),
}


RECORD_REQUIRED = {
    "子零件/原材料/外协工序名称": ("零件/部件名称", "部件名称", "子零件名称", "材料名称", "工序名称", "ComponentName"),
    "子件号或材料牌号": ("分部件零件号", "子件号", "ComponentNumber", "材料牌号", "GradeCode"),
    "分供方全称": ("供应商名称", "分供方", "SupplierName"),
    "生产地址或产地": ("生产地点", "生产地址", "产地", "ProductionLocation"),
    "开发状态或质量体系认证状态": ("开发状态", "质量体系认证", "QSPassed"),
    "是否定点": ("是否定点", "定点"),
}


# MSL:2 layer two: the supplier's 编制/审核/批准 and UAES's 项目采购会签, when the template sets them.
SUPPLIER_EXTRA = ("编制", "审核", "批准")


PURCHASING = ("项目采购会签", "项目采购", "采购会签")


# MSL:4: words that mark an outsourced process, the clause's examples of one, and in-house marks.
OUTSOURCED = ("外协", "委外", "外委", "外购", "外包")


OUTSOURCED_KINDS = ("外协加工", "表面处理", "热处理", "焊接外委", "电镀")


IN_HOUSE = ("自制", "厂内", "内制")


FLOW_STEP = ("过程描述", "operationdescription", "工序描述", "工序名称", "processdescription")


def _found(text: str, spellings: tuple[str, ...]) -> bool:
    return any(compact(spelling) in text for spelling in spellings)


def _signer_label(text: str, names: tuple[str, ...]) -> str | None:
    """A sign-off label cell: the name alone, optionally with 人/者 and English, never a sentence that mentions it."""
    bare = re.sub(r"[\W_a-z0-9]+", "", text)
    for name in names:
        if bare in {compact(name), compact(name) + "人", compact(name) + "者"}:
            return name
    return None


# Only layout whitespace is discarded in a written identity; no case, punctuation or suffix correction.
def layout_id(value: str) -> str:
    return "".join(value.split())


DRAWING_TITLE = {"图纸", "零件图", "工程图", "drawing", "partdrawing", "engineeringdrawing"}


PARTS_TITLE = {"零件清单", "partslist", "零件清单partslist"}


TITLE = {
    "number": {"图号", "dwgno.", "dwgno", "drawingno.", "drawingno", "drawingnumber"},
    "name": {"名称", "零件名称", "designation", "partname"},
    "project": {"项目", "项目编号", "uaes项目编号", "project", "projectno.", "projectnumber"},
    "status": {"图纸状态", "drawingstatus"},
}


def title_key(label: Any) -> str | None:
    key = compact(label).replace("/", "")
    return next((field for field, names in TITLE.items() if key in names or any(key in {cn + en, en + cn} for cn in names if re.search(r"[\u3400-\u9fff]", cn) for en in names if en.isascii())), None)


def pdf_field(lines, labels, *, numbers=False):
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
            found[tuple(b)] = (b, v)
    return list(found.values())


MM = 72 / 25.4


# The bottom-right corner read: a 180 mm title block with its revision rows, and margin.
CORNER = (300 * MM, 120 * MM)


# Pages read per original; each costs at most two image requests (one when the first sees no drawing number).
PAGES = 6


_BOX = {"type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 1000}, "minItems": 4, "maxItems": 4}


_FIELD = {
    "type": ["object", "null"],
    "additionalProperties": False,
    "required": ["label", "value", "bbox"],
    "properties": {"label": {"type": "string"}, "value": {"type": "string"}, "bbox": _BOX},
}


SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["kind", *TITLE],
    "properties": {"kind": {"type": "string", "enum": ["drawing", "unknown"]}, **dict.fromkeys(TITLE, _FIELD)},
}


PROMPT = (
    "这是一份原件页面右下角的局部图像。只转写，不判断。"
    "图中有工程图标题栏（印有图号或 DWG No. 等栏目的表格）时 kind 填 drawing，否则填 unknown。"
    "逐栏查看这个标题栏，分别转写本图的图号（number）、名称（name）、项目或项目编号（project）、图纸状态（status）四栏："
    "label 照印刷原样抄该栏的标签文字；value 照原样抄该栏填写的内容，保留大小写、字符间的空格分组、后缀和中英文完整名称，不补字、不改字；"
    "bbox 是该栏（标签连同内容）在本图像中的位置，按从左上到右下的[x0,y0,x1,y1]千分坐标。"
    "不转写首次用于、相关图号、所属图纸、零件清单行、材料、订货规范等其他栏。标题栏里确实没有某一栏，或该栏看不清，才填 null，不推断。"
)


def corner(page: Any) -> fitz.Rect:
    rect = page.rect
    return fitz.Rect(max(rect.x0, rect.x1 - CORNER[0]), max(rect.y0, rect.y1 - CORNER[1]), rect.x1, rect.y1)


def _box(raw: Any) -> tuple[int, int, int, int] | None:
    """A place in whole per-mille coordinates of the image: neither a point nor the whole image."""
    if not isinstance(raw, list) or len(raw) != 4 or any(type(v) is not int for v in raw):
        return None
    x0, y0, x1, y1 = raw
    if not (0 <= x0 and x0 + 5 <= x1 <= 1000 and 0 <= y0 and y0 + 5 <= y1 <= 1000) or (x1 - x0) * (y1 - y0) >= 900_000:
        return None
    return (x0, y0, x1, y1)


def _key(field: str, value: str) -> str:
    return layout_id(value) if field == "number" else " ".join(value.split())


def _observed(raw: Any) -> tuple[bool, dict[str, tuple[str, str, tuple[int, int, int, int]]]]:
    """One observation: whether it saw a drawing title block, and each field printed under that field's own label."""
    if not isinstance(raw, dict):
        return False, {}
    found = {}
    for field in TITLE:  # noqa: F402
        record = raw.get(field)
        if not isinstance(record, dict) or title_key(record.get("label")) != field:
            continue
        value, box = record.get("value"), _box(record.get("bbox"))
        if not isinstance(value, str) or not value.strip() or box is None:
            continue
        # A drawing number is letters and digits in layout groups; a label or a sentence in its place is not one.
        if field == "number" and not (re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ./\-]*", value.strip()) and re.search(r"\d", value)):
            continue
        found[field] = (str(record["label"]).strip(), value.strip(), box)
    return raw.get("kind") == "drawing", found


def _version(item: Any) -> str:
    return str((getattr(item, "file_metadata", None) or {}).get("file_version_id") or item.audit_id)


def title_block(agent: Any, page: Any, where: str, cites: list) -> dict[str, Any]:
    """The drawing number, designation, project and status two observations of the title block agree on; each kept
    field's place goes to `cites`."""
    from documents.ocr.observation import ocr_observation_scope

    area = corner(page)
    zoom = min(4.0, 2400 / max(area.width, area.height))
    image = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), clip=area).tobytes("png")
    seen = []
    for number in (1, 2):
        with ocr_observation_scope(number):
            seen.append(_observed(agent.transcribe(image, PROMPT, SCHEMA, f"{where}的标题栏")))
        if "number" not in seen[0][1]:
            return {"kind": "unknown", "where": f"{where}（标题栏未读出图号）"}
    (drawing_1, first), (drawing_2, second) = seen
    record: dict[str, Any] = {"kind": "unknown", "where": where}
    for field in TITLE:  # noqa: F402
        if field not in first or field not in second:
            continue
        (label, value, a), (_label, other, b) = first[field], second[field]
        if _key(field, value) != _key(field, other):
            if field == "number":
                return {"kind": "unknown", "where": f"{where}（两次读取的图号不一致：{value}、{other}）"}
            continue
        # The model's boxes are coarse and vary between observations; the place cited covers both, inside the read corner.
        x0, y0, x1, y1 = min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])
        bbox = [round(area.x0 + x0 * area.width / 1000, 2), round(area.y0 + y0 * area.height / 1000, 2), round(area.x0 + x1 * area.width / 1000, 2), round(area.y0 + y1 * area.height / 1000, 2)]
        record[field] = value
        cites.append(
            (
                {
                    "kind": "pdf_region",
                    "page": page.number + 1,
                    "bbox": bbox,
                    "coordinate_system": "pdf_points_unrotated",
                    "read_region": [round(v, 2) for v in area],
                    "engine": "ocr_llm",
                    "observations": 2,
                    "fact": f"drawing_title_{field}",
                },
                f"{label}：{value}",
                True,
            )
        )
    if "number" not in record:
        record["where"] = f"{where}（第二次读取未读出图号）"
    elif drawing_1 and drawing_2:
        record["kind"] = "drawing"
    return record


def _page(agent: Any, item: Any, page: Any, cites: list) -> dict[str, Any]:
    where = f"{original_name(item)} 第{page.number + 1}页"
    # Only upright visible strings, not oblique watermarks crossing the form's cells.
    lines = [
        (fitz.Rect(span["bbox"]), span["text"].strip())
        for block in page.get_text("dict", flags=0)["blocks"]
        for line in block.get("lines", [])
        if line["dir"][0] > 0.99
        for span in line["spans"]
        if span["text"].strip() and span.get("alpha", 255)
    ]

    def cite(box: Any, label: str, value: str) -> None:
        cites.append(({"kind": "pdf_region", "page": page.number + 1, "bbox": [round(v, 2) for v in box], "fact": label}, value, False))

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
    values = {field: pdf_field(lines, labels, numbers=field == "number") for field, labels in TITLE.items()}
    headings = {compact(text) for _, text in lines}
    layout = bool(headings & DRAWING_TITLE or headings & {"scale", "比例"} and headings & {"版本", "version", "sheet", "页次"})
    if layout and len(values["number"]) == 1 and len(values["name"]) == 1:
        record: dict[str, Any] = {"kind": "drawing", "where": where}
        for field, found in values.items():
            if len(found) == 1:
                box, value = found[0]
                record[field] = value
                cite(box, field, value)
        return record
    return title_block(agent, page, where, cites)


def drawing_pages(agent: Any, item: Any, *, limit: int = PAGES, until_drawing: bool = False) -> list[dict[str, Any]]:
    """Each page of a same-round original, up to `limit`: {"kind": "drawing" | "parts_list" | "unknown", "where", number, name, ...}.

    Only a PDF is read here; any other original is unknown. Pages past the limit are unknown, not read. A page is read
    once per agent; every call cites what was read on it, since each clause carries its own evidence."""
    path = Path(str(item.file_url))
    if path.suffix.lower() != ".pdf":
        return [{"kind": "unknown", "where": original_name(item)}]
    metadata = getattr(item, "file_metadata", None) or {}
    expected = metadata.get("source_sha256") or metadata.get("sha256")
    if expected and hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise GuardStop(Decision.ERR, "冻结的关联资料已变化，尚未取得业务结论。")
    cache = agent.__dict__.setdefault("_drawing_pages_cache", {})
    found = []
    with fitz.open(str(path)) as document:
        for page in document:
            if page.number >= min(limit, PAGES):
                found.append({"kind": "unknown", "where": f"{original_name(item)} 第{page.number + 1}页（超出读取页数上限，未读）"})
                continue
            key = (_version(item), page.number)
            if key not in cache:
                cites: list = []
                cache[key] = (_page(agent, item, page, cites), cites)
            record, cites = cache[key]
            for locator, value, visual in cites:
                agent.legacy().witness(locator, value, _version(item), visual=visual)
            found.append(record)
            if until_drawing and record["kind"] == "drawing":
                break
    return found or [{"kind": "unknown", "where": original_name(item)}]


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


_MATERIAL_NODE = re.compile(r"^(核心原材料|主体材料|基体材料|原材料|原料|材料牌号|配方辅料|辅料)(?:进料检验|入库|进料|检验)?\s*[:：]\s*(.+)$")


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


def _entries(kind, text, where, required=True):
    # 顿号 enumerates distinct obligations, not aliases; slash has no universal meaning in a designation.
    return [Entry(kind, value.strip(), where, required) for value in re.split(r"[、；;]", text) if value.strip()]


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
        return entries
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
    section = agent.section(sheet, "材料清单区")
    serial = section.column("材料序号")
    header, start = section.resolved.header_row, serial.data_start_row
    height, width = agent.extent(sheet)
    heads = {col: " ".join(dict.fromkeys(str(sheet.cell(r, col).value() or "") for r in range(header, start))) for col in range(1, width + 1)}
    known.intersection_update(_list_columns(heads.values()))
    try:
        own = agent.field_value(ctx, sheet, "零件号", agent.res.PART_NUMBER)
    except GuardStop:
        own = ""  # A missing top-level number never exempts an operation.
    # A blank/mis-merged serial cell cannot hide a material or an outsourced operation.
    # Only enter the body above the explicitly labelled signature block; templates can have lookups below it.
    body = {row.row_index for row in section.rows("材料序号")}
    filled = sheet.scan_non_empty(row_min=start, row_max=height, col_min=1, col_max=width)
    footer = min((c.row_index for c in filled if compact(re.split("[:：]", str(c.value()), maxsplit=1)[0]) in {compact(v) for v in agent.res.SIGNATURES}), default=height + 1)
    for c in filled:
        if c.row_index < footer and c.row_index not in body and _is_column(heads[c.col_index], (*_MATERIAL, *_OPERATION)) and not _is_column(c.value(), (*_MATERIAL, *_OPERATION)):
            agent.cite(sheet, c.row_index, c.col_index)
            raise unable(f"清单{sheet.title}第{c.row_index}行有材料或工序内容但未能归入记录，不能判已核全。")
    entries = []
    for i in sorted(body):
        values = [(c, head, str(v).strip()) for c, head in heads.items() if (v := sheet.cell(i, c).value()) is not None and str(v).strip()]
        if not any(c != serial.header_col for c, _, _ in values):
            continue
        for c, head, _ in values:
            if _is_column(head, (*_MATERIAL, *_OPERATION, *_SOURCE)):
                agent.cite(sheet, i, c)
        facts = _list_row([(h, v) for _, h, v in values], f"{sheet.title} 第{i}行", own)
        entries.extend(facts)
    return entries


def _material_fields(cells, where, *, listed):
    fields = [(head, value) for head, value in cells if _is_column(head, _MATERIAL)]
    # Retain all material fields with different core/aux scopes. Prefer a grade to its name within the same scope.
    found = []
    for core in (True, False, None):
        scoped = [(h, v) for h, v in fields if (True if _labels(h, _CORE) else False if _labels(h, _AUX) else None) is core]
        grades = [(h, v) for h, v in scoped if _labels(h, ("牌号", "grade"))]
        for _, val in grades or scoped:
            found.extend(_entries("材料", val, where, True if listed else core))
    return found


def _flow_row(cells, where):
    """A node, and only the named columns of that node. Never join unrelated rows or arbitrary PDF text."""
    descriptions = [v for h, v in cells if _flow_header(h)]
    roles = _sourcing(cells)
    found = []
    for desc in descriptions:
        if material := _MATERIAL_NODE.fullmatch(desc):
            kind, name = material.groups()
            found.extend(_entries("材料", name, where, False if kind in _AUX else True if kind in _CORE else None))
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
            found.extend(_entries("外协项", desc, where, "外协" in local_roles or desc in OUTSOURCED_KINDS))
    if roles and not descriptions:
        raise unable(f"流程图{where}有来源标识，但无法定位该工序名称。")
    found.extend(_material_fields(cells, where, listed=False))
    return found


def _flow_entries(agent, ctx, item):
    from audit.checker_lib.uaes import materials

    if Path(str(item.file_url)).suffix.lower() == ".pdf":
        return _pdf_entries(agent, item, _flow_row)

    facts = []
    seen = False
    with agent.reading(ctx, item, materials.drawing_for_materials):
        for ws in ctx.workbook.worksheets:
            sheet = Sheet(ctx, ws)
            rows, cols = agent.extent(sheet)
            heads = [c for c in sheet.scan_non_empty(row_min=1, row_max=rows, col_min=1, col_max=cols) if _flow_header(c.value())]
            for h in sorted({c.row_index for c in heads}):
                seen = True
                labels = [str(sheet.cell(h, c).value() or "") for c in range(1, cols + 1)]
                end = min((c.row_index for c in heads if c.row_index > h), default=rows + 1)
                for i in range(h + 1, end):
                    cells = [(label, str(val).strip()) for c, label in enumerate(labels, 1) if label and (val := sheet.cell(i, c).value()) is not None and str(val).strip()]
                    entries = _flow_row(cells, f"{original_name(item)}!{ws.title} 第{i}行")
                    if entries:
                        facts.extend(entries)
                        for col, label in enumerate(labels, 1):
                            if (_flow_header(label) or _is_column(label, (*_MATERIAL, *_SOURCE))) and sheet.cell(i, col).has_data():
                                agent.cite(sheet, i, col)
    if not seen:
        raise unable(f"流程图{original_name(item)}未读到可定位的工序列，不能判已核全。")
    return facts


def _pdf_entries(agent, item, read_row: Callable, known=None):
    """Only native table rows can certify the location on an original PDF. Free text is not a flow node."""
    import fitz

    def serial_label(value):
        return compact(value).rstrip(".") in {"序号", "序号no", "no", "itemno", "number"}

    def is_header(row):
        return any(_flow_header(v) for v in row) if known is None else any(serial_label(v) for v in row) and bool(_list_columns(row))

    entries = []
    version = str((item.file_metadata or {}).get("file_version_id") or item.audit_id)
    with fitz.open(str(item.file_url)) as doc:
        for page in doc:
            seen = False
            if page.get_text().strip() and not any(abs(fitz.Rect(img["bbox"]) & page.rect) >= 0.8 * abs(page.rect) for img in page.get_image_info()):
                for table in page.find_tables().tables:
                    rows = table.extract()
                    header = next((i for i, row in enumerate(rows) if is_header(row)), None)
                    if header is None:
                        continue
                    seen = True
                    if known is not None:
                        known.intersection_update(_list_columns(rows[header]))
                    for i in range(header + 1, len(rows)):
                        cells = [(h, val.strip()) for h, val in zip(rows[header], rows[i], strict=True) if h and val and val.strip()]
                        if known is not None and not any(serial_label(h) for h, _ in cells):
                            if any(_labels(h, (*_MATERIAL, *_OPERATION)) for h, _ in cells):
                                raise unable(f"{original_name(item)}第{page.number + 1}页有无法归行的材料或外协项。")
                            continue
                        where = f"{original_name(item)} 第{page.number + 1}页表格第{i + 1}行"
                        entries.extend(read_row(cells, where))
                        for c, (head, val) in enumerate(zip(rows[header], rows[i], strict=True)):
                            bbox = table.rows[i].cells[c]
                            if bbox and val and (_flow_header(head) or _is_column(head, (*_MATERIAL, *_OPERATION, *_SOURCE))):
                                agent.legacy().witness({"kind": "pdf_region", "page": page.number + 1, "bbox": list(bbox)}, val, version)
            if not seen:
                raise unable(f"{original_name(item)}第{page.number + 1}页未能把文字定位到原件表行，不能判已核全。")
    return entries


def check_trace(agent, ctx):
    flows = related_by_content(agent, _FLOW)
    if flows.missing:
        return "NA", "同批次未提交过程流程图，本条不适用。"
    known = {"外协项", "材料"}
    if Path(str(agent.audit_file.file_url)).suffix.lower() == ".pdf":
        records = _pdf_entries(agent, agent.audit_file, lambda cells, where: _list_row(cells, where, ""), known)
    else:
        records = [entry for sheet in agent.lists(ctx) for entry in _list_entries(agent, ctx, sheet, known)]
    if not records:
        raise unable("未从分供清单的原件记录行取得材料或外协项名称，不能据此判不存在。")
    nodes = [entry for item in flows.items for entry in _flow_entries(agent, ctx, item)]
    if not nodes:
        raise unable("流程图未读到可定位的节点；不能据此判不存在。")
    pending, missing, matched = [], [], []
    for left, right in ((records, nodes), (nodes, records)):
        index = {(r.kind, key): r for r in right for key in r.keys()}
        kinds = {r.kind for r in right}
        for entry in left:
            if entry.required is False:
                continue
            same = next((index[entry.kind, key] for key in sorted(entry.keys()) if (entry.kind, key) in index), None)
            if same:
                matched.append(f"{entry.where}“{entry.text}”↔{same.where}“{same.text}”")
            elif left is nodes and entry.kind not in kinds and entry.required and entry.keys() and entry.kind in known:
                missing.append(f"{entry.where}“{entry.text}”在清单中无{entry.kind}记录")
            else:
                pending.append(f"{entry.where}“{entry.text}”未取得同一{entry.kind}的对应依据")
    if missing:
        return "NG", "；".join(missing[:5]) + "。"
    if pending or not matched:
        raise unable("；".join([*pending[:5], "尚未能确认逐项双向对应，不能用泛称、相邻行或其他牌号补证。"]))
    return "PASS", "分供清单与流程图的材料及外协项逐项双向对应：" + "；".join(matched[:6]) + "。"


_HAN = re.compile(r"[\u3400-\u9fff]")


_ACTIVE = {"在用", "有效", "现行", "active", "current"}


_INACTIVE = {"作废", "失效", "已作废", "已替代", "obsolete", "superseded", "withdrawn", "inactive"}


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


class UaesMaterials(UaesExcelAgent):
    """The reader and clause checks of this document type."""

    DOCUMENT_MODULE = resources

    EXTRA_RESOURCE = combine(resources.DOCUMENT)

    def lists(self, ctx: RuleContext) -> list[Sheet]:
        sheets = Table(ctx).find_sheets("材料清单", on_missing=Decision.IGNORE)
        if not sheets:
            if self.untabled() or self.unread_pages():
                raise unable("PDF原件未能读出表格，检查程序未能读取材料及分供方清单，需人工复核。")
            raise unable("检查程序未能找到“材料及分供方清单”工作表，需人工复核。")
        return sheets

    def labels(self, sheet: Sheet, aliases: tuple[str, ...]) -> list:
        wanted = {compact(alias) for alias in aliases}
        rows, columns = self.extent(sheet)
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
        if sheet.ws.parent is not self._workbook_cache:
            return None
        return drawing_anchors(str(self.audit_file.file_url), sheet.title)

    @staticmethod
    def leaf_label(labels: list[str]) -> str:
        return "/".join(re.split(r"\s{2,}|\n|　", label.strip())[0] for label in labels)

    @rule("材料清单除备注外逐字段非空")
    def rule_1(self, ctx: RuleContext):
        problems, unknown, checked = [], [], 0
        for sheet in self.lists(ctx):
            for name, aliases in resources.HEADER_FIELDS.items():
                cells = self.beside(ctx, sheet, aliases)
                if len(cells) != 1:
                    unknown.append(f"未能定位“{name}”字段")
                elif not cells[0].has_data():
                    text = f"{name}（{cells[0].ws.cell(cells[0].row_index, cells[0].col_index).coordinate}）为空"
                    problems.append(Place.of(text, sheet, cells[0].row_index, cells[0].col_index))
            section = self.section(sheet, "材料清单区")
            header, serial = section.resolved.header_row, section.column("材料序号")
            _rows, width = self.extent(sheet)
            # Each column is named by the header rows above the data; one choice spreads over a group of columns.
            leaves: dict[int, tuple[str, str | None]] = {}
            for column in range(1, width + 1):
                labels = list(dict.fromkeys(str(sheet.cell(row, column).value() or "").strip() for row in range(header, serial.data_start_row)))
                labels = [label for label in labels if label]
                if not labels or any("备注" in label for label in labels):
                    continue
                group = None if any(compact(own) in compact("".join(labels)) for own in resources.OWN_FIELDS) else next((name for name in resources.CHOICE_GROUPS if name in compact(labels[0])), None)
                leaves[column] = (self.leaf_label(labels), group)
            pictures = self.pictures(sheet)
            for row in section.rows("材料序号"):
                index = row.row_index
                filled = {column for column in leaves if sheet.cell(index, column).has_data()}
                for column, (label, _group) in leaves.items():
                    if resources.PICTURE in label and column not in filled and pictures and _covers(pictures, (index, index), (column, column)):
                        filled.add(column)
                if not filled - {serial.header_col}:
                    continue  # A numbered template row nobody filled in is not a listed item.
                checked += 1
                empty_groups = set()
                for column, (label, group) in leaves.items():
                    if column in filled:
                        continue
                    if group is not None:
                        if not any(other in filled for other, (_label, member) in leaves.items() if member == group):
                            empty_groups.add(group)
                    elif resources.PICTURE in label and pictures is None:
                        unknown.append(Place.of(f"第{index}行{label}的图片是否存在未能从原件读取", sheet, index, column))
                    else:
                        problems.append(Place.of(f"第{index}行{label}为空", sheet, index, column))
                # An unselected choice names the first column of its group.
                first = {group: min(column for column, (_label, member) in leaves.items() if member == group) for group in empty_groups}
                problems.extend(Place.of(f"第{index}行{group}未选择", sheet, index, first[group]) for group in sorted(empty_groups))
        if problems:
            return "NG", "材料及分供方清单除备注外有空字段：" + "；".join(map(self.named, problems[:12])) + ("等" if len(problems) > 12 else "") + "。"
        if unknown:
            raise unable("检查程序未能确认：" + "；".join(map(self.named, unknown[:8])) + "，需人工复核。")
        if not checked:
            raise unable("材料及分供方清单没有已填写的物料行，不能按空清单通过。")
        return "PASS", f"已逐行核实{checked}个物料行及表头字段，除备注外均已填写。"

    @rule("供应商及UAES两方工程师实际签字")
    def rule_2(self, ctx: RuleContext):
        blank, open_ = [], []
        for sheet in self.lists(ctx):
            pictures = self.pictures(sheet)
            height, width = self.extent(sheet)
            for role in resources.SIGNATURES:
                found = [cell for cell in sheet.scan_non_empty(row_min=1, row_max=height, col_min=1, col_max=width) if compact(cell.value()).startswith(compact(role))]
                if len(found) != 1:
                    raise unable(f"“{sheet.title}”中{'未能定位' if not found else '有多处'}“{role}”签字栏，检查程序未能读取，需人工复核。")
                label = found[0]
                merged = ctx.ops.get_detailed_merge_info(sheet.ws, label.row_index, label.col_index)
                rows = (merged.min_row, merged.max_row) if merged else (label.row_index, label.row_index)
                start = (merged.max_col if merged else label.col_index) + 1
                written = any(sheet.cell(row, column).has_data() for row in range(rows[0], rows[1] + 1) for column in range(start, width + 1))
                # The signature line right of the label: no writing and no picture or drawing there is no signature.
                if not written and pictures is not None and not _covers(pictures, rows, (start, width)):
                    blank.append(role)
                else:
                    open_.append(role)
        if blank:
            return "NG", "材料及分供方清单" + "、".join(blank) + "处没有签字（签字栏右侧没有文字、图片或手写图形）。"
        # What is on a signature line (a picture, handwriting) is read from the image of the original.
        labels = {
            "supplier_signature": "供应商负责工程师签字/Supplier Authorized Signature",
            "ne_signature": "UAES NE工程师签字/UAES NE Signature",
            "sqe_signature": "UAES SQD/SQE工程师签字/UAES SQD/SQE Signature",
        }
        return self.visual({name: f"“{label}”标签右侧的签字横线上有实际签名（手写或签名图片）；横线空白为false。" for name, label in labels.items()}, "三方实际签字", fails_unidentified=True)

    @rule("同项目同物料独立图纸的零件名称和编号")
    def rule_3(self, ctx: RuleContext):
        sheets = self.lists(ctx)
        if len(sheets) != 1:
            raise unable(f"原件有{len(sheets)}份材料及分供方清单，尚不能确定按哪一份核对图纸，需人工复核。")
        sheet = sheets[0]
        part = self.field_value(ctx, sheet, "零件号", resources.PART_NUMBER)
        name = self.field_value(ctx, sheet, "零件名称", resources.PART_NAME)
        project = self.field_value(ctx, sheet, "UAES项目编号", resources.PROJECT)
        drawings = related_by_content(self, _DRAWING)
        if drawings.missing:
            self.need("图纸")
            return "NG", "同批次没有图纸独立文件，请复审或提交图纸文件一起审核。"
        if _placeholder(_identity(part)):
            raise unable(f"清单零件号为“{part}”，不能用于配对同物料编号的图纸，需人工复核。")
        same, unknown = [], []
        for item in drawings.items:
            found = self.drawing_shows(ctx, item, part)
            if found is True:
                same.append(item)
            elif found is None:
                unknown.append(Related([item]).names[0])
        if not same:
            if unknown:
                raise unable(f"同批次图纸（{'、'.join(unknown)}）的零件号未能读取，尚不能确认是否为物料编号“{part}”的图纸，需人工复核。")
            return "NG", f"同批次图纸（{'、'.join(drawings.names)}）均不是物料编号“{part}”的图纸，请复审或提交同物料编号的图纸一起审核。"
        if len(same) > 1:
            raise unable(f"同批次有{len(same)}份物料编号“{part}”的图纸（{'、'.join(Related(same).names)}），尚不能确定按哪一份核对，需人工复核。")
        drawing = same[0]
        # The clause pairs by project as well; then the drawing's part name must be the list's.
        if _placeholder(_identity(project)):
            raise unable(f"清单UAES项目编号为“{project}”，尚不能确认图纸是否同项目，需人工复核。")
        if not self.drawing_mentions(ctx, drawing, project):
            raise unable(f"图纸{Related([drawing]).names[0]}未能读取到项目“{project}”，尚不能确认同项目，需人工复核。")
        if not self.drawing_mentions(ctx, drawing, name):
            raise unable(f"图纸{Related([drawing]).names[0]}未能读取到零件名称“{name}”，尚不能确认与清单一致，需人工复核。")
        return "PASS", f"同批次图纸{Related([drawing]).names[0]}与清单同项目“{project}”、零件号“{part}”、零件名称“{name}”一致。"

    def drawing_cells(self, ctx: RuleContext, item: Any) -> list[str] | None:
        """Every cell value of a spreadsheet drawing (read as evidence of its version); None for a PDF.

        Values keep their spaces; `_names` compares them as identities."""
        if str(item.file_url).lower().endswith(".pdf"):
            return None
        values: list[Any] = []
        with self.reading(ctx, item, drawing_for_materials):
            for worksheet in ctx.workbook.worksheets:
                sheet = Sheet(ctx, worksheet)
                rows, columns = self.extent(sheet)
                values.extend(str(cell.value()) for cell in sheet.scan_non_empty(row_min=1, row_max=rows, col_min=1, col_max=columns))
        return values

    def drawing_mentions(self, ctx: RuleContext, item: Any, value: str) -> bool:
        """Whether a cell (or PDF text line) of the drawing writes exactly `value`, alone or after a label."""
        wanted = _identity(value)
        cells = self.drawing_cells(ctx, item)
        if cells is None:
            import fitz

            with fitz.open(str(item.file_url)) as document:
                cells = "".join(page.get_text() for page in document).splitlines()
        return any(wanted in _names(cell) for cell in cells)

    def drawing_shows(self, ctx: RuleContext, item: Any, part: str) -> bool | None:
        """Whether a same-round drawing is of this part number; None when its identity cannot be read."""
        if self.drawing_mentions(ctx, item, part):
            return True
        cells = self.drawing_cells(ctx, item)
        if cells is not None:
            # Every cell was read; a spreadsheet without drawn objects that never names the part is another part's.
            from audit.checker_lib.excel import load_workbook

            path = str(item.file_url)
            book = load_workbook(path)
            try:
                drawn = any(drawing_anchors(path, title) != [] for title in book.sheetnames)
            finally:
                book.close()
            return None if drawn else False
        # A PDF drawing's title block is often lettered with strokes outside the text layer: its number is
        # transcribed from the image (not confirmed against the expected one), and compared here.
        number = self.drawing_title(item).get("drawing_number")
        if not number:
            return None
        return _identity(part) == _identity(number)

    @property
    def res(self) -> Any:
        return resources

    # ---- MSL:1 ----
    def header_area(self, sheet: Sheet, header_row: int) -> list:
        return [cell for cell in self.cells_of(sheet, 1, header_row - 1)]

    def cells_of(self, sheet: Sheet, first: int, last: int) -> list:
        _rows, columns = self.extent(sheet)
        if last < first:
            return []
        return sheet.scan_non_empty(row_min=first, row_max=last, col_min=1, col_max=columns)

    @rule("材料产品及分供清单非备注字段不得为空，字段缺失与内容为空分开计")
    def msl_1(self, ctx: RuleContext):
        missing: list[str] = []
        empty: list[Any] = []
        unknown: list[Any] = []
        checked = 0
        for sheet in self.lists(ctx):
            section = self.section(sheet, "材料清单区")
            header, serial = section.resolved.header_row, section.column("材料序号")
            # Header fields: labels above the table, each with its value right of it.
            labels = {cell: cell_text(cell) for cell in self.header_area(sheet, header)}
            for name, spellings in HEADER_REQUIRED.items():
                if not any(_found(text, spellings) for text in labels.values()):
                    missing.append(f"表头“{name}”")
            for name, aliases in self.res.HEADER_FIELDS.items():
                cells = self.beside(ctx, sheet, aliases)
                if len(cells) != 1:
                    unknown.append(f"未能定位表头“{name}”的填写位置")
                elif not cells[0].has_data():
                    empty.append(Place.of(f"表头{name}", sheet, cells[0].row_index, cells[0].col_index))
            # Record columns, named by the header rows above the data.
            _rows, width = self.extent(sheet)
            leaves: dict[int, tuple[str, str | None]] = {}
            heads: dict[int, str] = {}
            for column in range(1, width + 1):
                texts = list(dict.fromkeys(str(sheet.cell(row, column).value() or "").strip() for row in range(header, serial.data_start_row)))
                texts = [text for text in texts if text]
                if not texts:
                    continue
                heads[column] = compact("".join(texts))
                if any("备注" in text for text in texts):
                    continue
                own = any(compact(field) in compact("".join(texts)) for field in self.res.OWN_FIELDS)
                group = None if own else next((name for name in self.res.CHOICE_GROUPS if name in compact(texts[0])), None)
                leaves[column] = (self.leaf_label(texts), group)
            for name, spellings in RECORD_REQUIRED.items():
                if not any(_found(text, spellings) for text in heads.values()):
                    missing.append(f"表体“{name}”列")
            pictures = self.pictures(sheet)
            for row in section.rows("材料序号"):
                index = row.row_index
                filled = {column for column in leaves if sheet.cell(index, column).has_data()}
                for column, (label, _group) in leaves.items():
                    if self.res.PICTURE in label and column not in filled and pictures and _covers(pictures, (index, index), (column, column)):
                        filled.add(column)
                if not filled - {serial.header_col}:
                    continue  # A numbered template row nobody filled in is not a record.
                checked += 1
                empty_groups = set()
                for column, (label, group) in leaves.items():
                    if column in filled:
                        continue
                    if group is not None:
                        if not any(other in filled for other, (_label, member) in leaves.items() if member == group):
                            empty_groups.add(group)
                    elif self.res.PICTURE in label and pictures is None:
                        unknown.append(Place.of(f"第{index}行{label}的图片是否存在未能从原件读取", sheet, index, column))
                    else:
                        empty.append(Place.of(f"第{index}行{label}", sheet, index, column))
                first = {group: min(column for column, (_label, member) in leaves.items() if member == group) for group in empty_groups}
                empty.extend(Place.of(f"第{index}行{group}（未选择）", sheet, index, first[group]) for group in sorted(empty_groups))
        parts = []
        if missing:
            parts.append(f"字段缺失{len(missing)}项（模板中没有这一字段）：" + "、".join(missing))
        if empty:
            parts.append(f"内容为空{len(empty)}处（有该字段但未填写）：" + "；".join(map(self.named, empty[:12])) + ("等" if len(empty) > 12 else ""))
        if parts:
            return "NG", "材料产品及分供清单" + "。".join(parts) + "。"
        if unknown:
            raise unable("检查程序未能确认：" + "；".join(map(self.named, unknown[:8])) + "，需人工复核。")
        if not checked:
            raise unable("材料产品及分供清单没有已填写的记录行，不能按空清单通过。")
        return "PASS", f"表头字段齐全并已填写；已逐行核实{checked}条记录，除备注外字段齐全且均已填写。"

    # ---- MSL:2 ----
    def sign_line(self, ctx: RuleContext, sheet: Sheet, label: Any, pictures: Any) -> tuple[bool, tuple[int, int]]:
        """Whether anything is written or drawn right of a sign-off label, and the rows of its line."""
        _height, width = self.extent(sheet)
        merged = ctx.ops.get_detailed_merge_info(sheet.ws, label.row_index, label.col_index)
        rows = (merged.min_row, merged.max_row) if merged else (label.row_index, label.row_index)
        start = (merged.max_col if merged else label.col_index) + 1
        written = any(sheet.cell(row, column).has_data() for row in range(rows[0], rows[1] + 1) for column in range(start, width + 1))
        if written or pictures is None:
            return True, rows
        return _covers(pictures, rows, (start, width)), rows

    @rule("必签三方签字与按模板设置的附加签署栏")
    def msl_2(self, ctx: RuleContext):
        sheets = self.lists(ctx)
        blank: list[str] = []
        fields: dict[str, str] = {}
        extra_blank: list[str] = []
        extra_names: dict[str, str] = {}
        supplier_extra: list[str] = []
        for sheet in sheets:
            pictures = self.pictures(sheet)
            height, width = self.extent(sheet)
            cells = sheet.scan_non_empty(row_min=1, row_max=height, col_min=1, col_max=width)
            for index, role in enumerate(self.res.SIGNATURES):
                found = [cell for cell in cells if compact(cell.value()).startswith(compact(role))]
                if len(found) != 1:
                    raise unable(f"“{sheet.title}”中{'未能定位' if not found else '有多处'}“{role}”签字栏，检查程序未能读取，需人工复核。")
                drawn, _rows = self.sign_line(ctx, sheet, found[0], pictures)
                if not drawn:
                    blank.append(role.replace("签字", ""))
                else:
                    fields[f"must_{index}"] = f"“{role}”标签右侧的签字横线上有实际签名（手写或签名图片）；横线空白、只有打印体姓名为false。"
            # Layer two: only the columns the template sets.
            for cell in cells:
                text = cell_text(cell)
                name = _signer_label(text, SUPPLIER_EXTRA + PURCHASING)
                if name is None:
                    continue
                cell.value()
                drawn, _rows = self.sign_line(ctx, sheet, cell, pictures)
                key = f"extra_{len(extra_names)}"
                extra_names[key] = name
                if name in SUPPLIER_EXTRA:
                    supplier_extra.append(name)
                if not drawn:
                    extra_blank.append(name)
                else:
                    fields[key] = f"“{name}”签署栏有手写签字（打印体姓名不算）；栏位空白为false。"
        if supplier_extra and not blank and not extra_blank:
            fields["supplier_seal"] = "供应商签署区（编制、审核、批准栏或共用盖章处）至少有一处供应商印章。"
        problems = []
        if blank:
            problems.append("必签三方中" + "、".join(blank) + "未签字（签字栏右侧没有文字、图片或手写图形）")
        if extra_blank:
            problems.append("附加签署栏" + "、".join(extra_blank) + "空白，签署不闭环")
        if problems:
            return "NG", "材料产品及分供清单" + "；".join(problems) + "。"
        values, _unreadable = self._from_legacy(lambda agent: agent.visual_observation(fields))
        must = [self.res.SIGNATURES[int(name.split("_")[1])].replace("签字", "") for name, value in values.items() if name.startswith("must_") and value is False]
        extra = [extra_names[name] for name, value in values.items() if name in extra_names and value is False]
        if must:
            problems.append("必签三方中" + "、".join(must) + "未签字")
        if extra:
            problems.append("附加签署栏" + "、".join(extra) + "没有手写签字，签署不闭环")
        if values.get("supplier_seal") is False:
            problems.append("供应商侧签署区没有印章，签署不闭环")
        if problems:
            return "NG", "材料产品及分供清单" + "；".join(problems) + "。"
        if any(value is None for value in values.values()):
            raise unable("签字或印章尚未能从原件全部核实，需人工复核。")
        layer = "；模板设有附加签署栏" + "、".join(dict.fromkeys(supplier_extra)) + "，均已签署" if supplier_extra else "；模板未设附加签署栏，不计缺项"
        return "PASS", "供应商负责工程师、UAES NE工程师、UAES SQD/SQE工程师三方均已签字" + layer + "。"

    # ---- MSL:3 ----

    def records(self, ctx: RuleContext, sheet: Sheet, part: str) -> list[dict[str, Any]]:
        """Each filled record: its row, names (part/material), and whether the list marks it outsourced.

        The record of the part itself (its part number is the list's own part number) is the part being made,
        not an outsourced item; its material is still a raw material."""
        section = self.section(sheet, "材料清单区")
        header, serial = section.resolved.header_row, section.column("材料序号")
        _rows, width = self.extent(sheet)
        heads = {column: compact("".join(str(sheet.cell(row, column).value() or "") for row in range(header, serial.data_start_row))) for column in range(1, width + 1)}
        name_columns = [column for column, head in heads.items() if _found(head, ("零件/部件名称", "部件名称", "子零件名称", "工序名称"))]
        material_columns = [column for column, head in heads.items() if _found(head, ("材料名称和材料牌号", "材料牌号", "材料名称"))]
        outsourced_columns = [column for column, head in heads.items() if _found(head, ("外协", "Subcontract", "国产", "进口"))]
        number_columns = [column for column, head in heads.items() if _found(head, ("零件号", "PartNo", "分部件零件号", "子件号"))]
        own = _identity(part) if part else ""
        found = []
        for row in section.rows("材料序号"):
            index = row.row_index
            values = {column: str(sheet.cell(index, column).value() or "").strip() for column in heads}
            if not any(value for column, value in values.items() if column != serial.header_col):
                continue
            text = compact("".join(values.values()))
            itself = bool(own) and any(_identity(values[column]) == own for column in number_columns if values[column])
            found.append(
                {
                    "row": index,
                    "names": [values[column] for column in name_columns if values[column]],
                    "materials": [values[column] for column in material_columns if values[column]],
                    "outsourced": not itself and (any(values[column] for column in outsourced_columns) or _found(text, OUTSOURCED)),
                    "itself": itself,
                    "text": text,
                }
            )
        return found

    def identity_fields(self, ctx: RuleContext, item: Any) -> list[dict]:
        """A PDF drawing's identity from its own title block; a workbook's from its cells.

        Keep the original's own identity distinct from related drawings, BOM rows and order specifications."""
        path = Path(str(item.file_url))
        if path.suffix.lower() == ".pdf":
            return drawing_pages(self, item)
        expected = (item.file_metadata or {}).get("source_sha256") or (item.file_metadata or {}).get("sha256")
        if expected:
            with path.open("rb") as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != expected:
                    raise OSError("冻结的关联资料已变化。")
        if path.suffix.lower() in {".xls", ".xlsx", ".xlsm"}:
            found = []
            with self.reading(ctx, item, drawing_for_materials):
                for ws in ctx.workbook.worksheets:
                    sheet = Sheet(ctx, ws)
                    rows, width = self.extent(sheet)
                    cells = sheet.scan_non_empty(row_min=1, row_max=rows, col_min=1, col_max=width)
                    fields: dict[Any, Any] = {}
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
                        merged = ctx.ops.get_detailed_merge_info(ws, cell.row_index, cell.col_index)
                        col = (merged.max_col if merged else cell.col_index) + 1
                        if col <= width:
                            raw: Any = str(sheet.cell(cell.row_index, col).value() or "").strip()
                            if raw and not title_key(raw):
                                fields.setdefault(field, set()).add(raw)
                    if kind == "drawing" and "number" not in fields:
                        kind = "unknown"
                    found.append({"kind": kind, "where": f"{original_name(item)}!{ws.title}", **{k: next(iter(v)) for k, v in fields.items() if len(v) == 1}})
            return found or [{"kind": "unknown", "where": original_name(item)}]
        return [{"kind": "unknown", "where": original_name(item)}]

    @rule("同批图纸的零件名称与零件号一致")
    def msl_3(self, ctx: RuleContext):
        sheets = self.lists(ctx)
        if len(sheets) != 1:
            raise unable(f"原件有{len(sheets)}份材料及分供方清单，尚不能确定按哪一份核对图纸，需人工复核。")
        sheet = sheets[0]
        refs = related_by_content(self, _DRAWING)
        if not refs.items:
            self.need("图纸")
            return "NG", "同批次没有图纸独立文件。"
        part = self.field_value(ctx, sheet, "零件号", self.res.PART_NUMBER)
        if _placeholder(compact(part)):
            raise unable(f"清单零件号为“{part}”，不能用于配对图纸。")
        records = []
        for item in refs.items:
            try:
                records.extend(self.identity_fields(ctx, item))
            except GuardStop as stop:
                if stop.status != Decision.UNABLE:
                    raise
                records.append({"kind": "unknown", "where": original_name(item)})
        drawings = [r for r in records if r["kind"] == "drawing" and r.get("number")]
        unknown = [r["where"] for r in records if r["kind"] == "unknown" or r["kind"] == "drawing" and not r.get("number")]
        lists = "；已按表头排除零件清单：" + "、".join(r["where"] for r in records if r["kind"] == "parts_list") if any(r["kind"] == "parts_list" for r in records) else ""
        same = [r for r in drawings if layout_id(r["number"]) == layout_id(part)]
        if not same:
            if unknown:
                raise unable("尚不能确认图纸类型或本件图号：" + "、".join(unknown) + lists + "。")
            self.need("图纸", part=part)
            if not drawings:
                return "NG", "同批次没有图纸独立文件" + lists + "。"
            details = "；".join(f"{r['where']} 图号“{r['number']}”" for r in drawings)
            return "NG", f"比对源错配：清单零件号“{part}”；{details}。没有同号图纸，未比较零件名称{lists}。"
        # Project and designation cannot obscure an already established wrong-number source.
        project = self.field_value(ctx, sheet, "UAES项目编号", self.res.PROJECT)
        name = self.field_value(ctx, sheet, "零件名称", self.res.PART_NAME)
        if _placeholder(compact(project)) or not name:
            raise unable("已找到同号图纸，但清单的项目或零件名称无法用于核对。")
        eligible = [r for r in same if r.get("project") and layout_id(r["project"]) == layout_id(project)]
        if not eligible:
            if unknown or any(not r.get("project") for r in same):
                raise unable(f"找到零件号“{part}”的图纸，但尚不能从图纸字段确认项目“{project}”。")
            return "NG", f"同号图纸所列项目（{'、'.join(r['project'] for r in same)}）均不是清单项目“{project}”。"
        # A superseded drawing cannot supply the one matching name. If different candidates exist,
        # a positive match needs evidence it is current; an unconfirmed candidate cannot prove a negative.
        usable = [r for r in eligible if compact(r.get("status")) not in _INACTIVE]
        if not usable and not unknown and all(r.get("project") for r in same):
            return "NG", f"同项目、同件号“{part}”的图纸均明确标记为非在用。"
        matches = [r for r in usable if name in complete_designations(r.get("name", ""))[0]]
        current = next((r for r in matches if compact(r.get("status")) in _ACTIVE), None)
        distinct = len({r.get("name") for r in usable}) > 1
        matched = current or next((r for r in matches if not distinct and not r.get("status")), None)
        if matched:
            return "PASS", f"{matched['where']} 的项目“{project}”、图号“{matched['number']}”、图纸名称“{matched['name']}”与清单完整名称“{name}”一致。"
        if matches:
            raise unable("同号同项目图纸虽有相同的完整名称，但不能从原件确认该图在用。")
        if unknown or any(not r.get("project") for r in same) or any(not r.get("name") or not complete_designations(r["name"])[1] for r in usable):
            raise unable("候选图纸身份、项目或完整名称边界未读全，不能判为名称不一致。")
        names = "；".join(f"{r['where']}：{r['name']}" for r in usable)
        return "NG", f"零件名称不一致：同项目、同号图纸名称“{names}”，清单名称“{name}”。"

    @rule("按材料或外协工序逐项双向溯源")
    def msl_4(self, ctx: RuleContext):
        from audit.checker_lib.uaes.materials import check_trace

        return check_trace(self, ctx)
