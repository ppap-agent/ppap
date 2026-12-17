"""Located header, row, identity and drawing observations from characteristic lists and related originals."""

from __future__ import annotations

import re
import unicodedata
import zipfile
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Any, NamedTuple
from zipfile import BadZipFile

from documents.files.printed import printed_text_blocks, printed_words
from documents.files.text_rows import page_scanned
from documents.model_access import ModelUnavailable
from documents.ocr.observation import ocr_observation_scope
from documents.original import Original
from documents.table.address import ref
from pydantic import Field

from audit.checker_lib.source_facts import MissingFact, UnknownFact
from audit.checker_lib.uaes.control_plan import _independent_name, _spec_key
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.identity import labelled_number, parts_in
from audit.checker_lib.uaes.materials import drawing_identity, drawing_pages
from audit.checker_lib.uaes.native import NativeFacts, header
from audit.checker_lib.uaes.resources import combine, control_plan
from audit.checker_lib.uaes.resources import special_list as resources
from audit.checker_lib.uaes.table_read import TableRead
from audit.checker_lib.uaes.tables import HOLLOW, PLACEHOLDERS, TableFacts, filled_cells, open_tables, required_section, sheet_extent
from audit.checker_lib.uaes.visual import transcribe_field
from audit.checker_lib.uaes.workbook_drawings import drawing_regions
from audit.clauses import _target_batch, read_failure
from audit.contracts import AuditInput, EvidenceSource, GroupContextInput
from audit.engine.rule_engine import ReadAbort, RuleContext, Sheet, Table
from audit.engine.rule_engine.context import unable
from audit.engine.rule_engine.contracts import ColumnModel, SectionModel, SheetModel
from audit.engine.rule_engine.excel_ops import DefaultExcelOps
from audit.fact_questions import PROMPT_LIMIT, FactQuestion
from audit.kinds import PpapDocumentType
from audit.models import ExcelRange, ModelObservation, PdfPage
from audit.proofs import ReadFailure
from audit.tools.batch import counterpart_kind_matches, original_name, version_of
from audit.tools.compare import compact
from audit.tools.label_binding import LabelBinding, bind_label
from audit.tools.locate import source_title_location
from audit.tools.read import evidence_source
from audit.tools.scan_transcription import UNREADABLE
from audit.tools.visual import VisualFactsUnavailable, read_detail, visual_frame

NAMES = ("特性名称", "过程特性名称")

# Said of a list whose header states its one part while the body has no part column.
NO_PART_COLUMN = "（表体没有件号列，表体全部行按本件号的行判定；提醒：请在表体加件号列）"


def characteristic_rows(ctx: RuleContext) -> list[tuple[str, Any, dict]]:
    """(sheet title, row, resolved columns) of every row that numbers, names or values a characteristic."""
    found = []
    for sheet in Table(ctx).find_sheets("特殊特性清单"):
        section = required_section(sheet, "特殊特性区")
        columns = section.columns(optional=("特性编号", "零件", *NAMES, "特性值", "特性类别"))
        for row in section.rows_from(columns):
            found.append((sheet.title, row, columns))
    return found


def filled(row, name: str, columns: dict) -> bool:
    return name in columns and bool(compact(row.value(name)))


ORDINARY = {"", "/"}


_SAFETY = {"cc", "sc/1", "1", "s", "★", "安全", "关键"}


_MAJOR = {"sc", "sc/2", "2", "d", "f", "重要", "主要", "跑道框"}


_KNOWN = _SAFETY | _MAJOR | {"yc", "ys", "3", "5"}


_TOKEN = re.compile(r"sc/[12]|安全|关键|重要|主要|跑道框|[a-z]+|\d+|[^\s,，、;；/]")


_SERIAL = re.compile(r"^\s*\d+(?:\s*-\s*\d+)?\s*[#＃]\s*(?:-\s*\d+)?")


_CODE = r"(?:[1235sdf]|cc|sc(?:/[12])?|yc|ys|★)"


_CLASS_SUFFIX = re.compile(rf"(?<=[一-鿿\s,，、]){_CODE}(?:[\s,，、]+{_CODE})*\s*(?=[（(]|$)", re.I)


# The header fields SCL:1 names, by the labels the lists write them under. "编制者"/"Prepared By"/"Made by"/"作成"/
# "作成者" are the preparer in a header or signature area (product owner, 2026-12-04).
HEADER_FIELDS = {
    "零件号": ("零件号", "零件编号", "物料编号", "partno", "partnumber", "产品件号", "code"),
    "零件名称": ("零件名称", "产品名称", "物料名称", "partname", "name"),
    "版次或日期": ("版次", "版本", "version", "rev", "revision", "release", "日期", "date", "修订日期", "revisiondate", "releasedate"),
    "编制人": ("编制", "prepared", "madeby", "编制人", "编制者", "preparedby", "作成", "作成者"),
}
# "code" and "name" name the part only beside 零件号 or a part name in the same head ("产品名称/零件号 Name / Code").
_PART_HEAD_ONLY = ("code", "name")


def header_fields(value: Any) -> set[str]:
    """The HEADER_FIELDS a header cell names (product owner, 2026-12-04): a segment of the cell, split at "/" and line
    breaks and taken before any inline value ("编制：张三"), or the Chinese or the Latin part of a bilingual segment, is
    one of the labels as a whole. "Supplier Name", "SPPC Name" and "供应商名称/代码 Supplier Name/ Code" name no part
    field."""
    segments: set[str] = set()
    for piece in re.split(r"[/\n]", unicodedata.normalize("NFKC", "" if value is None else str(value))):
        whole = normalized(piece.split(":", 1)[0]).strip(".")
        zh = "".join(char for char in whole if "一" <= char <= "鿿")
        latin = "".join(char for char in whole if not "一" <= char <= "鿿").strip(".")
        segments |= {whole, zh, latin} - {""}
    named = {field for field, labels in HEADER_FIELDS.items() if segments & {label for label in labels if label not in _PART_HEAD_ONLY}}
    if named & {"零件号", "零件名称"}:
        named |= {field for field, labels in HEADER_FIELDS.items() if segments & {label for label in labels if label in _PART_HEAD_ONLY}}
    return named


def normalized(value: Any) -> str:
    return "".join(unicodedata.normalize("NFKC", "" if value is None else str(value)).split()).casefold()


def _feature_value(read: TableRead, row, role: str) -> str | None:
    """None is an open operand. Only a verified empty cell yields the empty string."""
    if role not in row.columns:
        return None
    observed = row.observation(role)
    if observed.state in {"missing", "unresolved"}:
        return None
    if observed.state == "blank":
        site = Sheet(row.ctx, row.ws), row.row_index, row.columns[role].header_col
        return None if read.uncomputed(*site) or read.drawn(*site) is not False else ""
    text = str(observed.value).strip()
    return None if UNREADABLE in text or text in {"■", "█"} else text


def row_observations(read: TableRead, rows):
    """Read each record and the original cells contributing its independent matching keys and its mark."""
    items, cells = [], []
    for title, row, columns in rows:
        names = {c: _feature_value(read, row, c) for c in NAMES if c in columns}
        selected = next((c for c, name in names.items() if name != ""), None)
        name = names[selected] if selected else "" if names else None
        spec = _feature_value(read, row, "特性值")
        mark = _feature_value(read, row, "特性类别")
        if normalized(mark) not in ORDINARY and not valid_mark(mark):
            mark = None
        region = ""
        if columns:
            # A region named by the list itself; N/A is not a tie breaker.
            for cell in row.ws[row.section.header_row]:
                if normalized(cell.value) in {"图纸区域", "drawingzone", "工序位置", "processposition"}:
                    value = str(row.ws.cell(row.row_index, cell.column).value or "").strip()
                    if UNREADABLE not in value and normalized(value) not in {"", "/", "n/a", "na", "-"}:
                        region = value
                    break
        places = [(row.ws, row.row_index, columns[c].header_col) for c in (selected, "特性值", "特性类别") if c in columns]
        coords = [ws.cell(r, c).coordinate for ws, r, c in places]
        cells.append(places)
        items.append(Feature(f"“{title}”!{'/'.join(coords)}", name, spec, mark, region))
    return items, cells


def position_key(feature: Feature) -> str:
    return normalized(feature.position)


def mark_tokens(value: Any) -> list[str]:
    """The class codes a mark writes; codes side by side are separated by commas or spaces alike ("3 5" is 3 and 5)."""
    text = ",".join(unicodedata.normalize("NFKC", "" if value is None else str(value)).split())
    return _TOKEN.findall(normalized(text).replace("／", "/"))


LEVEL = {**dict.fromkeys(_SAFETY, "安全/关键级"), **dict.fromkeys(_MAJOR, "重要/主要级")}


def characteristic_name(value: Any) -> str:
    text = unicodedata.normalize("NFKC", "" if value is None else str(value)).split("\n")[0]
    return normalized(_CLASS_SUFFIX.sub("", _SERIAL.sub("", text).strip()))


# Match complete annotations rather than finding classification words in free text
# (e.g. “非关键特性” must not become “关键特性”).
def _qualifiers(value):
    text = unicodedata.normalize("NFKC", str(value or "")).strip()
    return {normalized(v) for v in [text, *re.findall(r"[(]([^()]+)[)]", text)] if v}


def process_reference(value):
    qualifiers = _qualifiers(value)
    return bool(qualifiers & {"仅作过程参考", "过程参考", "普通", "普通特性", "非关键尺寸"}) or any(v.startswith(("普通工艺", "普通非关键")) for v in qualifiers)


def self_declared_class(value: Any) -> str:
    """The class a numbered name writes after itself: "3#孔径  3,5" is 3,5."""
    text = unicodedata.normalize("NFKC", "" if value is None else str(value))
    for annotation in _qualifiers(text):
        if annotation in {kind + suffix for kind in ("安全", "关键", "安全关键", "重要", "特殊") for suffix in ("", "特性")}:
            return annotation
    match = re.search(r"^\s*\d+(?:-\d+)?#.*?[一-鿿]\s*((?:[1235])(?:\s*[,，、\s]\s*[1235])*)\s*(?:[（(].*)?$", text)
    return match.group(1) if match else ""


# Geometric tolerance symbols as the list writes them in words (the drawing transcription is asked for the words).
_GEOMETRY = {
    "∥": "平行度",
    "//": "平行度",
    "⊕": "位置度",
    "⌖": "位置度",
    "⊥": "垂直度",
    "◎": "同轴度",
    "⏥": "平面度",
    "▱": "平面度",
    "○": "圆度",
    "⌭": "圆柱度",
    "↗": "圆跳动",
    "⌰": "全跳动",
    "⌯": "对称度",
    "∠": "倾斜度",
    "⌒": "线轮廓度",
    "⌓": "面轮廓度",
}


def tolerance_key(value: Any) -> str:
    """Compare the whole specification; presentation changes never erase datums, their order or quantities."""
    text = unicodedata.normalize("NFKC", "" if value is None else str(value))
    for symbol, word in _GEOMETRY.items():
        text = text.replace(symbol, word)
    if any(word in text for word in _GEOMETRY.values()):
        text = re.sub(r"(?<=[a-z])\s+(?=[a-z](?:\b|$))", "|", text, flags=re.I)
    text = normalized(text).replace("×", "x")
    text = re.sub(r"[φø⌀∅]", "φ", text)
    return re.sub(r"\+(\d+(?:\.\d+)?)/-\1(?![\d.])", r"±\1", text)


class Feature(NamedTuple):
    where: str
    name: str | None
    spec: str | None
    mark: str | None
    position: str = ""
    mark_place: Place | None = None
    key_places: tuple[Place, ...] = ()

    @property
    def open_key(self) -> bool:
        return self.name is None or self.spec is None


class Sight(NamedTuple):
    page: int
    bbox: tuple[float, ...]  # PDF points
    tile: int
    reading: int
    feature: Feature
    frame: tuple[float, ...]  # the associated dimension, not a neighbouring stacked frame
    native: bool
    located: bool


_DRAWING_PROMPT = (
    "转写零件图纸裁片中所有带特性类别小框/旗标的实际尺寸或形位公差，不含图例或标题栏示例。只转写原件，不做审核。"
    "bbox 仅框住该特性旁的类别小框/旗标，frame 只框住与该标记相连的尺寸或形位框，不含标记，切勿借上下相邻框的标识。两框都按本裁片从左上到右下的[x0,y0,x1,y1]千分坐标；两处相同尺寸须分别列出。"
    "dimension 保留数量、尺寸、公差、形位符号及完整有序基准，如 4X 位置度 Φ0.1 A-B G。"
    "name 单独转写该特性的文字名称或形位框首格符号（⌖写位置度），不得用基本尺寸、公差数字、序号、类别或位置代替名称。"
    "mark 原样转写类别码；view 原样转写该视图或区域；若裁片截断或不确定字段写null，明确原处没写名称才写空串。"
    "complete 仅当本裁片覆盖范围中的标记均已逐一读清时为 true。"
)


_TileBox = Annotated[list[float], Field(min_length=4, max_length=4)]


class DrawingMark(ModelObservation):
    bbox: _TileBox
    frame: _TileBox
    dimension: str | None
    name: str | None
    mark: str | None
    view: str | None


class DrawingTile(ModelObservation):
    complete: bool
    items: list[DrawingMark]


def same_box(a, b):
    """Two proposed locations for the actual mark frame, not two sightings of the same tolerance in a tile."""
    w, h = min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return False
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - w * h
    return w * h / union >= 0.5


def page_box(box, coords: _TileBox) -> tuple[float, ...]:
    if not (0 <= coords[0] < coords[2] <= 1000 and 0 <= coords[1] < coords[3] <= 1000):
        return ()
    return tuple(round((box.x0 + v * box.width / 1000) if i % 2 == 0 else (box.y0 + v * box.height / 1000), 2) for i, v in enumerate(coords))


def attached(mark, frame):
    """A flag beside the corresponding frame, not the same symbol beside the row above or below."""
    if not mark or not frame or same_box(mark, frame):
        return False
    for axis, cross in [(0, 1), (1, 0)]:
        h = min(mark[cross + 2] - mark[cross], frame[cross + 2] - frame[cross])
        overlap = min(mark[cross + 2], frame[cross + 2]) - max(mark[cross], frame[cross])
        gap = max(mark[axis], frame[axis]) - min(mark[axis + 2], frame[axis + 2])
        if overlap >= 0.5 * h and -0.35 * h <= gap <= h:
            return True
    return False


def native_at(box, words):
    return " ".join(w[4] for w in words if box[0] <= (w[0] + w[2]) / 2 <= box[2] and box[1] <= (w[1] + w[3]) / 2 <= box[3])


def pair_keys(feature):
    name, spec = characteristic_name(feature.name or ""), tolerance_key(feature.spec)
    # A number or dimension repeated in the name field is not an independent name.
    if not re.search(r"[a-z一-鿿]", name) or tolerance_key(name) == spec:
        name = ""
    return (name, spec)


def could_match(open_item: Feature, other: Feature) -> bool:
    """A missing component leaves only keys consistent with the observed components open."""
    name, spec = pair_keys(other)
    return (open_item.name is None or characteristic_name(open_item.name) == name) and (open_item.spec is None or tolerance_key(open_item.spec) == spec)


def transcription(feature):
    # On one original "SC/1" and "CC" are competing transcriptions, even though they are the same *level* across originals.
    return normalized(feature.name), tolerance_key(feature.spec), tuple(mark_tokens(feature.mark)), normalized(feature.position)


def valid_mark(mark):
    tokens = mark_tokens(mark)
    return bool(tokens) and all(token in _KNOWN for token in tokens)


def described(f):
    return f"{f.where} 名称“{f.name}”、规格“{f.spec}”、类别“{f.mark}”" + (f"、区域/工序“{f.position}”" if f.position else "")


_REVISION_LABEL = re.compile(r"改版理由|revisionreason|修改说明|修订说明|变更履历")


def embedded_graphics(path: Path) -> bool | None:
    """Presence of a graphics, image or embedded-object part. Uninspected carriers are unknown."""
    if path.suffix.lower() not in {".xlsx", ".xlsm"}:
        return None
    try:
        with zipfile.ZipFile(path) as archive:
            return any(name.startswith(("xl/media/", "xl/drawings/", "xl/embeddings/")) for name in archive.namelist())
    except (OSError, BadZipFile):
        return None


_SIGN_LABELS = {
    "prepared": ("编制", "编制人", "作成", "作成者", "preparedby", "madeby"),
    "checked": ("审核", "审核人", "checkedby", "reviewedby"),
    "approved": ("批准", "批准人", "approvedby"),
    "stamp": ("共用盖章处", "共同盖章处", "盖章处", "盖章"),
}


def _sign_role(text: object) -> str | None:
    label = re.split(r"[/：:\n（(]", str(text), maxsplit=1)[0]
    if prefix := re.match(r"^(?:客户|顾客|customer|uaes)(.*)", normalized(label)):
        if re.search(r"签|审核|批准|确认|sign|approv|check|review", prefix[1]):
            return "customer"
        return "customer_section" if not prefix[1] or prefix[1] in {"方", "栏"} else None
    name = "".join(ch for ch in label if "一" <= ch <= "鿿") or normalized(label)
    return next((role for role, labels in _SIGN_LABELS.items() if name.removeprefix("供应商") in labels), None)


@dataclass
class SigningFields:
    supplier: dict[str, ExcelRange | PdfPage | None] = field(default_factory=dict)
    customer: list[ExcelRange | PdfPage | None] = field(default_factory=list)

    def add(self, role: str, area: ExcelRange | PdfPage | None) -> None:
        if role == "customer":
            self.customer.append(area)
        else:
            self.supplier[role] = None if role in self.supplier else area


def _signing_role(role: str, preceding: list[str], line: list[str]) -> str | None:
    if role == "customer_section":
        return None
    if "customer_section" in preceding or "customer" in preceding:
        return "customer" if role != "stamp" else None
    if role in {"stamp", "customer"} or {"prepared", "checked", "approved"} <= set(line):
        return role
    return None


def _pdf_signing_fields(doc: Original) -> SigningFields:
    """A signature box immediately above a printed role cell, bounded by the preceding rule."""
    import fitz

    fields = SigningFields()
    with fitz.open(doc.path) as pdf:
        for page in pdf:
            labels = [(role, fitz.Rect(word[:4])) for word in printed_words(page) if (role := _sign_role(word[4]))]
            if not labels or page.rotation:
                continue
            boxes = [p["rect"] for p in page.get_drawings() if len(p["items"]) == 1 and p["items"][0][0] == "re"]
            for name, label in labels:
                line = [(name, box) for name, box in labels if box.y0 < label.y1 and box.y1 > label.y0]
                role = _signing_role(name, [r for r, box in line if box.x0 < label.x0], [r for r, _ in line])
                if role is None:
                    continue
                cells = [box for box in boxes if box.contains(label)]
                if len(cells) != 1:
                    fields.add(role, None)
                    continue
                cell = cells[0]
                center = (cell.x0 + cell.x1) / 2
                top = max((box.y1 for box in boxes if box.x0 < center < box.x1 and box.y1 < cell.y0 and box.width >= cell.width and box.height < label.height), default=None)
                region = fitz.Rect(cell.x0, top, cell.x1, cell.y1) if top is not None else None
                fields.add(role, PdfPage(page=page.number + 1, region=tuple(region)) if region and not any(region.intersects(box) for _, box in labels if box != label) else None)
    return fields


def signing_fields(doc: Original, ctx: RuleContext) -> SigningFields:
    """Locate each signing role and any separate common seal field."""
    if doc.path.suffix.lower() == ".pdf":
        return _pdf_signing_fields(doc)
    fields = SigningFields()
    for sheet in Table(ctx).find_sheets("特殊特性清单"):
        labels: dict[int, list[tuple[int, str]]] = {}
        for cell in filled_cells(sheet):
            if role := _sign_role(cell.value()):
                labels.setdefault(cell.row_index, []).append((cell.col_index, role))
        height, width = sheet_extent(sheet)
        graphics = drawing_regions(doc, sheet.title, height, width)
        for row, line in labels.items():
            roles = [role for _, role in line]
            # A centred label can extend left of its own cell. Move the shared cut only
            # through an empty, unmerged cell with no drawing from the neighbouring role.
            edges = [column for column, _ in line] + [width + 1]
            for i, (column, _) in enumerate(line):
                pad = column - 1
                if pad < 1 or graphics is None or sheet.ws.cell(row, column).alignment.horizontal not in {"center", "right"}:
                    continue
                if sheet.ws.cell(row, pad).value is None and not ctx.ops.get_detailed_merge_info(sheet.ws, row, pad) and not any(y0 <= row <= y1 and x0 <= pad <= x1 for y0, x0, y1, x1 in graphics):
                    edges[i] = pad
            for i, (column, name) in enumerate(line):
                role = _signing_role(name, roles[:i], roles)
                if role is None:
                    continue
                left, right = edges[i], edges[i + 1] - 1
                merged = ctx.ops.get_detailed_merge_info(sheet.ws, row, column)
                bottom = merged.max_row if merged else row
                overlaps = graphics is None or any(
                    y0 <= bottom and y1 >= row and x0 <= right and x1 >= left and not (row <= y0 <= y1 <= bottom and left <= x0 <= x1 <= right) for y0, x0, y1, x1 in graphics
                )
                fields.add(role, None if overlaps else ExcelRange(sheet=sheet.title, start=ref(row, left), end=ref(bottom, right)))
    return fields


def _pgqp1_document() -> tuple:
    """The PGQP1 important characteristic list as the UAES PGQP1 resource declares it."""
    rows, columns = resources.WHOLE_SHEET_ROWS, resources.WHOLE_SHEET_COLS
    return (
        (SheetModel(canonical_name="PGQP1", include_keywords=("pgqp1",), match_mode="exact"),),
        (
            SectionModel(
                header_search_max_row=rows,
                header_search_max_col=columns,
                canonical_name="重要特性区",
                sheet_name="PGQP1",
                header_anchors=("特性项目", "特殊特性", "测量设备"),
                header_hit=3,
                header_compact_match=True,
                row_anchors=("特性项目", "特殊特性"),
                row_anchor_match="any",
                row_stop_on_first_blank=False,
                row_max_blank_streak=rows,
                row_stop_markers=("5. Product Audit", "产品审核"),
            ),
        ),
        (
            ColumnModel(canonical_name="特性项目", section_name="重要特性区", aliases=("Items/项目",)),
            ColumnModel(canonical_name="特殊特性", section_name="重要特性区", aliases=("SC/特殊特性",)),
            ColumnModel(canonical_name="规格公差", section_name="重要特性区", aliases=("特性值", "公差", "规格/公差", "规格公差", "Specification", "Tolerance")),
            ColumnModel(canonical_name="位置", section_name="重要特性区", aliases=("图纸区域", "工序位置", "Drawing zone", "Process position")),
            ColumnModel(canonical_name="测量设备", section_name="重要特性区", aliases=("Measuring Equipment\n测量设备",)),
        ),
    )


PGQP1_LAYOUTS = (resources.STITCHED, resources.PER_PAGE)


_NUMBER_LABELS = {"零件号", "零件编号", "物料编号", "产品件号", "partno", "partnumber", "code"}


_COMBINED_LABELS = {"产品名称", "零件名称", "name", "partname"}


def number_label(value, *, combined=False):
    """A part number head, every "/"-segment a known label; a bare "Code" or "Name / Code" is not one (_PART_HEAD_ONLY)."""
    tokens = {normalized(x).rstrip(":.") for x in re.split(r"[/／\n]+", str(value or "").strip())} - {""}
    return bool(tokens & _NUMBER_LABELS) and tokens <= (_NUMBER_LABELS | _COMBINED_LABELS if combined else _NUMBER_LABELS) and bool(tokens - set(_PART_HEAD_ONLY))


def bilingual_number_label(value) -> bool:
    """A label writing a part number head in Latin and in Chinese without a separator: 「Part Number零件号」."""
    found = re.fullmatch(r"([a-z.]+)([一-鿿]+)|([一-鿿]+)([a-z.]+)", normalized(value).rstrip(":."))
    return found is not None and all(part.strip(".") in _NUMBER_LABELS - set(_PART_HEAD_ONLY) for part in found.groups() if part)


def part_column(label: Any, *, combined: bool = False) -> bool:
    # In the list body the rule explicitly permits a standalone Code column.
    return normalized(label) == "code" or number_label(label, combined=combined)


def row_numbers(row, columns):
    field = columns["零件"]
    label = row.ws.cell(row.section.header_row, field.header_col).value
    return (labelled_number if part_column(label) else parts_in)(row.value("零件"))


def incomplete_part_rows(rows) -> bool:
    return any(len(row_numbers(row, cols)) != 1 for _title, row, cols in rows if "零件" in cols)


_DATE = re.compile(r"(?:19|20)\d{2}\s*[-./年]\s*\d{1,2}(?:\s*[-./月]\s*\d{1,2})?")


def _dated(cells) -> bool:
    return any(isinstance(cell.value, (datetime, date)) or _DATE.search(str(cell.value or "")) for cell in cells)


def list_rows(ctx: RuleContext) -> list[tuple[str, Any, dict]]:
    """The characteristic rows, without a change-history block that sits under the table (V040 writes its records
    above their own label row "序号No. 改版理由Revision reason 日期Date …")."""
    rows = characteristic_rows(ctx)
    kept = []
    for title, row, columns in rows:
        sheet = row.ws
        label = None
        for line in range(row.row_index, min(sheet.max_row, row.row_index + 8) + 1):
            if any(_REVISION_LABEL.search(normalized(cell.value)) for cell in sheet[line] if cell.value is not None):
                label = line
                break
        # A revision record carries its date; a characteristic row above the label without one stays in the table.
        if label == row.row_index or label is not None and all(any(cell.value not in (None, "") for cell in sheet[line]) for line in range(row.row_index, label)) and _dated(sheet[row.row_index]):
            continue
        # The resolver can see a cover field above the table. Only a label in the actual column header
        # makes this a per-row part number (a serial column beneath a Part No. cover field is not one).
        if "零件" in columns and not part_column(sheet.cell(row.section.header_row, columns["零件"].header_col).value, combined=True):
            columns = {k: v for k, v in columns.items() if k != "零件"}
        kept.append((title, row, columns))
    return kept


def labelled_parts(path: str):
    """Yield a written value together with its original location; never span PDF pages/blocks to find a value."""
    for number, place, _written in written_parts(path):
        yield number, place


def written_parts(path: str, *, below: bool = False):
    """(part number, original location, the field's value as the original writes it: 「F01RD 0Y77601」 for F01RD0Y77601).
    With ``below``, a workbook label whose row carries no number also takes the cell under it (a header form's
    「Part Number零件号」 over its value, a table's 零件号 column over its first row): only to say what a file writes."""
    suffix = Path(path).suffix.lower()
    if suffix == ".pdf":
        import fitz

        with fitz.open(path) as document:
            for page in document:
                obscured: list[fitz.Rect] = []
                for *bounds, block, _number, _kind in printed_text_blocks(page, obscured=obscured):
                    if any(rect.intersects(bounds) for rect in obscured):
                        continue
                    lines = block.splitlines()
                    for n, line in enumerate(lines):
                        label, _, inline = line.replace("：", ":").partition(":")
                        if number_label(label):
                            value = inline.strip() or (lines[n + 1].strip() if n + 1 < len(lines) else "")
                            for number in labelled_number(value):
                                yield number, {"kind": "pdf_region", "page": page.number + 1, "bbox": bounds}, value
        return
    if suffix not in {".xlsx", ".xlsm", ".xls"}:
        return
    from audit.tools.read import native_workbook

    ops = DefaultExcelOps()
    with native_workbook(path) as book:
        for sheet in book.worksheets:
            positions = ops.iter_filled_cell_positions(sheet, row_min=1, row_max=sheet.max_row, col_min=1, col_max=sheet.max_column)
            for r, c in positions:
                cell = sheet.cell(r, c)
                text = str(cell.value or "").strip()
                # Bilingual labels often print a colon after each language.
                label, _, inline = re.sub(r"[:：]\s*\n", "\n", text).replace("：", ":").partition(":")
                if not (number_label(label) or below and bilingual_number_label(label)):
                    continue
                source = cell
                merge = ops.get_detailed_merge_info(sheet, r, c)
                if not inline.strip():
                    edge = merge.max_col if merge else c
                    source = sheet.cell(r, edge + 1) if edge < sheet.max_column else None
                written = inline.strip() or (str(source.value or "").strip() if source is not None else "")
                if below and not labelled_number(written):
                    bottom = merge.max_row if merge else r
                    source = sheet.cell(bottom + 1, c) if bottom < sheet.max_row else None
                    written = str(source.value or "").strip() if source is not None else ""
                    # Under a label a part number has digits; a word there (a customer's name) is none.
                    if not any(char.isdigit() for char in written):
                        continue
                if source is None:
                    continue
                for number in labelled_number(written):
                    yield number, {"kind": "xlsx_cell", "sheet": sheet.title, "cell": source.coordinate}, written


def _typed_parts(item: AuditInput, batch: GroupContextInput) -> list[tuple[str, EvidenceSource]]:
    """The part numbers a PFMEA or an MSA original writes as its own checker reads them (PFMEA:3 a header written with
    or without its label, MSA:2 the plan rows' 零件号), with their cells. Only to say what a file writes: nothing when it
    cannot be read that way."""
    from audit.checker_lib.uaes import fmea, msa

    def typed(kind: str) -> bool:
        return any(other.audit_id == item.audit_id for other in batch.get_files_by_type(kind))

    reader: Any = fmea.TABLES if typed("潜在过程失效模式及后果分析") else msa.read_msa if typed("测量系统分析评价") else None
    if reader is None:
        return []
    try:
        with reader(Original(version_of(item), Path(item.file_url)), batch) as (read, _finish):
            return read.part_sites(read.scope) if reader is fmea.TABLES else read.plan_part_sites(read.scope)
    except Exception:
        return []


def read_plan_marks(facts, ids, wanted, marked, pending):
    """Read anchored fields, not operation titles, legend entries or row-wide keyword matches."""
    roles = {col.canonical_name: col.aliases for col in control_plan.DOCUMENT[2]}
    spec = roles["CP规格公差"] + ("规格/公差", "specification/tolerance")
    mark = roles["CP特殊特性"] + ("特性类型", "special characteristic classification")
    names = (roles["CP产品特性"] + ("特性名称", "product characteristic"), roles["CP过程特性"] + ("process characteristic",))
    seen = False
    for table in facts.tables():
        layouts = []
        for name in names:
            try:
                layouts.append(facts.columns(table, {"name": name, "spec": spec, "mark": mark}))
            except (MissingFact, UnknownFact):
                continue
        if not layouts:
            values = [cell.get("value") for cell in table["cells"].values() if cell.get("state") == "known"]
            if any(header(value, mark) for value in values) and any(header(value, spec) for value in values):
                pending.update(wanted)  # A second, unresolved plan table cannot be discarded as an appendix.
            continue
        seen = True
        reader = facts.readers[table["id"]]
        for start, cols in layouts:
            # A part number printed on an unrelated sheet or in a data row is not this table's identity.
            headers = [(part, place) for part, place in ids if place.get("sheet") == table["id"] and int(re.search(r"\d+$", place["cell"])[0]) < start]
            if not headers:
                pending.update(wanted)
                continue
            identity_columns = [c for c in range(1, table["cols"] + 1) if number_label(reader.cell(start, c).get("value"))]
            for r in range(start + 1, table["rows"] + 1):
                n, s, m = (reader.cell(r, cols[role]) for role in ("name", "spec", "mark"))
                key = (_independent_name(n.get("value"), s.get("value")), _spec_key(s.get("value")))
                tag = m.get("value")
                candidates = {k for k in wanted if k[0] == key[0] or n.get("state") != "known" or (not k[0] or not key[0]) and k[1] == key[1]}
                if not candidates:
                    continue
                if identity_columns:
                    written = [reader.cell(r, c) for c in identity_columns]
                    identities = [labelled_number(cell.get("value")) if cell.get("state") == "known" else set() for cell in written]
                    if not all(len(values) == 1 for values in identities) or len(set.union(*identities)) != 1:
                        pending.update(candidates)
                        continue
                    if headers[0][0] not in identities[0]:
                        continue
                complete = all(key) and all(c.get("state") == "known" for c in (n, s, m))
                if complete and key in wanted:
                    for c in (*cols.values(), *identity_columns):
                        facts.cell(table, r, c)
                    facts.witness(headers[0][1], headers[0][0], facts.version)
                if m.get("state") == "known" and normalized(tag) in ORDINARY and (tag or facts.format != ".xls"):
                    continue
                if not complete or key not in candidates or not (tokens := set(mark_tokens(tag))) or not tokens <= _KNOWN:
                    pending.update(candidates)
                    continue
                evidence = evidence_source(facts.version, facts.cell_location(table, r, cols["mark"], m), tag)
                marked[key] = Place.at(f"控制计划“{table['id']}”第{r}行同一特性标为“{tag}”", evidence)
    if not seen:
        pending.update(wanted)


def _list_resource():
    sheets, sections, columns = resources.DOCUMENT
    aliases = {
        "零件": ("零件号", "Part No.", "Part No", "Code"),
        "特性名称": ("特性名称",),
        "特性值": ("规格/公差",),
        "特性类别": ("分类",),
    }
    columns = tuple(col.model_copy(update={"aliases": col.aliases + aliases[col.canonical_name]}) if col.canonical_name in aliases else col for col in columns)
    return combine((sheets, sections, columns), _pgqp1_document())


LAYOUT = _list_resource()

FORMATS = frozenset({".xlsx", ".xls", ".xlsm", ".pdf"})


@contextmanager
def read_feature_list(doc: Original, batch: GroupContextInput) -> Iterator[FeatureList]:
    batch = _target_batch(doc, batch)
    with open_tables(doc, LAYOUT, resources.PDF_SPECS, ("特殊特性清单",)) as tables, closing(TableRead(doc, batch, tables)) as read:
        yield FeatureList(doc, batch, read)


def labelled_cells(sheet: Sheet, aliases: tuple[str, ...], *, last_row: int | None = None):
    rows, columns = sheet_extent(sheet)
    if last_row is not None:
        rows = min(rows, last_row)
    if rows < 1:
        return
    for cell in sheet.scan_non_empty(row_min=1, row_max=rows, col_min=1, col_max=columns):
        if binding := bind_label(cell.value(), aliases):
            at, value = binding.located(sheet, cell)
            if value is not None and not any(bind_label(value, group) for group in HEADER_FIELDS.values()):
                yield str(value).strip(), at


def labelled(sheet: Sheet, aliases: tuple[str, ...], *, last_row: int | None = None) -> list[str]:
    return [value for value, _ in labelled_cells(sheet, aliases, last_row=last_row)]


@dataclass
class FeatureList:
    doc: Original
    batch: GroupContextInput
    read: TableRead
    drawing_cache: dict = field(default_factory=dict)
    identity_places: list[tuple] = field(default_factory=list, init=False)
    row_id_places: list[tuple] = field(default_factory=list, init=False)
    peer_id_places: list[tuple] = field(default_factory=list, init=False)
    # Where ``stated_parts`` read each other file's part number: part number -> its cells.
    stated_sources: dict[str, list[EvidenceSource]] = field(default_factory=dict, init=False)
    # A stated part number as its original writes it: what is quoted; the number itself is what is compared.
    stated_written: dict[str, str] = field(default_factory=dict, init=False)

    @property
    def tables(self) -> TableFacts:
        return self.read.facts

    def unreadable(self) -> str | None:
        if self.tables.scope.workbook is None:
            return "PDF原件未能读出表格"
        if pages := self.tables.unread_pages(self.doc):
            return f"原件第{'、'.join(map(str, pages))}页扫描内容未读全"
        return self.tables.limitation or None

    def drawings(self):
        """A4 is no less eligible than A0. Positive form identification excludes unrelated untyped PDFs."""
        if not self.batch:
            return []
        known = {}
        for kind, items in self.batch.by_doc_type.items():
            if kind and normalized(kind) not in {"unknown", "未知"}:
                for item in items:
                    known[item.audit_id] = known.get(item.audit_id, False) or bool(re.search(r"图纸|图样|drawing", str(kind), re.I))
        return [
            (item, known.get(item.audit_id, False))
            for item in self.batch.by_audit_id.values()
            if item.audit_id != self.doc.file_version_id and (known.get(item.audit_id) or (item.audit_id not in known and Path(str(item.file_url)).suffix.lower() == ".pdf"))
        ]

    def drawing_marks(self, item: AuditInput) -> tuple[list[Feature], list[str], tuple[tuple[EvidenceSource, ReadFailure], ...]]:
        """Return only physically located, consistent observations. An incomplete page is not negative evidence.

        Tiles are read one at a time: the execution's model gateway answers one request at a time and a request's wait
        counts against its own time limit."""
        import fitz

        version = str((getattr(item, "file_metadata", None) or {}).get("file_version_id") or item.audit_id)
        jobs, pending, sights, words = [], [], [], {}
        docname = original_name(item)
        with fitz.open(str(item.file_url)) as doc:
            for page in doc:
                p = page.number + 1
                if page_scanned(page) or page.rotation:
                    pending.append(f"{docname} p{p}未读取（无可用文字层/扫描页，或页面坐标未核实）")
                    continue
                words[p] = printed_words(page)
                nc, nr = max(1, round(page.rect.width / 850)), max(1, round(page.rect.height / 800))
                w, h = page.rect.width / nc, page.rect.height / nr
                pad = 0.06 * max(w, h)
                for r in range(nr):
                    for c in range(nc):
                        box = fitz.Rect(c * w - pad, r * h - pad, (c + 1) * w + pad, (r + 1) * h + pad) & page.rect
                        image = page.get_pixmap(dpi=min(220, max(1, int(2400 * 72 / max(box.width, box.height)))), clip=box).tobytes("png")
                        for k in (1, 2):
                            jobs.append((p, r * nc + c + 1, k, box, image))

        failures: dict[tuple[int, int], tuple[EvidenceSource, ReadFailure]] = {}
        for p, tile, reading, box, image in jobs:
            at = f"{docname} p{p}块{tile}读取{reading}"
            frame_source = visual_frame(PdfPage(page=p, region=tuple(box)), version=version)
            try:
                with ocr_observation_scope(reading):
                    result = read_detail(image, _DRAWING_PROMPT, DrawingTile, frame_source)
            except (ReadAbort, ModelUnavailable, VisualFactsUnavailable) as exc:
                if not read_failure(exc).unread:
                    raise
                pending.append(f"{at}未取得可核实的图像转写")
                continue
            if isinstance(result, ReadFailure):
                failures[p, tile] = frame_source, result
                self.tables.reads.include((frame_source,))
                continue
            if not result.complete:
                pending.append(f"{at}覆盖未核全")
            for e in result.items:
                b, frame = page_box(box, e.bbox), page_box(box, e.frame)
                if not b:
                    pending.append(f"{at}有未定位标记")
                    continue
                where = f"{docname} p{p} 框{b}"
                f = Feature(where, (e.name or "").strip(), (e.dimension or "").strip(), (e.mark or "").strip(), (e.view or "").strip())
                # A null/incomplete label/unknown mark at a real location also invalidates other reads there.
                located = None not in (e.dimension, e.name, e.mark) and valid_mark(f.mark) and attached(b, frame)
                native = False
                if located:
                    native_mark, native_spec = native_at(b, words[p]), tolerance_key(native_at(frame, words[p]))
                    agrees = mark_tokens(native_mark) == mark_tokens(f.mark)
                    if valid_mark(native_mark) and not agrees:
                        located = False
                    native = bool(f.name and f.spec and agrees and native_spec in {tolerance_key(f.spec), tolerance_key(f.name + f.spec)} and characteristic_name(f.name) in native_spec)
                sights.append(Sight(p, b, tile, reading, f, frame, native, located))
        groups: list[list[Sight]] = []
        for s in sights:
            overlaps = [g for g in groups if g[0].page == s.page and any(same_box(t.bbox, s.bbox) for t in g)]
            group = [s]
            for g in overlaps:
                groups.remove(g)
                group.extend(g)
            groups.append(group)
        confirmed = []
        for group in groups:
            first = group[0]
            passes = sorted({(s.tile, s.reading) for s in group})
            # Duplicate entries from one request are not votes. Different physical places never vote for each other.
            stable = (
                (any(s.native for s in group) or any({s.reading for s in group if s.tile == t.tile} == {1, 2} for t in group))
                and len(passes) == len(group)
                and all(
                    s.located and transcription(s.feature) == transcription(first.feature) and all(same_box(s.bbox, t.bbox) and s.frame and t.frame and same_box(s.frame, t.frame) for t in group)
                    for s in group
                )
            )
            for s in group:
                point = evidence_source(
                    version,
                    {
                        "kind": "pdf_region",
                        "page": s.page,
                        "bbox": list(s.bbox),
                        "coordinate_system": "pdf_points_unrotated",
                        "tile": s.tile,
                        "reading": s.reading,
                        "feature_bbox": list(s.frame),
                        "native_match": s.native,
                        "read_located": s.located,
                        "fact": "drawing_special_mark",
                    },
                    described(s.feature),
                    visual=True,
                )
                self.tables.reads.include((point,))
            if stable:
                mark = evidence_source(version, {"kind": "pdf_region", "page": first.page, "bbox": list(first.bbox), "coordinate_system": "pdf_points_unrotated"}, first.feature.mark, visual=True)
                label = evidence_source(version, {"kind": "pdf_region", "page": first.page, "bbox": list(first.frame), "coordinate_system": "pdf_points_unrotated"}, "", visual=True)
                confirmed.append(first.feature._replace(mark_place=Place.at(first.feature.where, mark), key_places=(Place.at(first.feature.where, label),)))
            elif not (len(group) == 1 and first.located and (first.page, first.tile) in failures):
                pending.append(f"{first.feature.where} 同一标记的位置、名称、规格或类别未稳定读实（块/轮{passes}）")
        return confirmed, pending, tuple(failures.values())

    def pgqp_rows(self, ctx, sheet, plan):
        section = required_section(sheet, "重要特性区")
        cols = section.columns(optional=("特性项目", "特殊特性", "测量设备", "规格公差", "位置"))
        result, pending = [], []
        if not {"特性项目", "特殊特性"} <= cols.keys():
            return [], [f"PGQP1“{original_name(plan)}”重要特性表未定位"]
        for row in section.rows_from(cols):
            source = f"PGQP1“{original_name(plan)}”{sheet.title}!{row.row_index}"
            name, mark = _feature_value(self.read, row, "特性项目"), _feature_value(self.read, row, "特殊特性")
            if normalized(name) in {"items/项目", "项目", "items"}:
                continue
            if name == mark == "":
                continue
            spec = _feature_value(self.read, row, "规格公差")
            pos = _feature_value(self.read, row, "位置") if "位置" in cols else ""
            places = [cols[c].header_col for c in ("特性项目", "规格公差", "特殊特性", "位置") if c in cols]
            coords = [row.ws.cell(row.row_index, col).coordinate for col in places]
            source = f"PGQP1“{original_name(plan)}”{sheet.title}!{'/'.join(coords)}"
            if len(result) < 2:
                for col in places:
                    self.tables.cite(row.ws, row.row_index, col)
            keys = tuple(Place.of(source, row.ws, row.row_index, cols[key].header_col) for key in ("特性项目", "规格公差", "位置") if key in cols)
            result.append(Feature(source, name, spec, mark if valid_mark(mark) else None, pos or "", Place.of(source, row.ws, row.row_index, cols["特殊特性"].header_col), keys))
        return result, pending

    def peers(self, kind: str):
        items = self.batch.by_doc_type.get(kind, ())
        return [item for item in items if item.audit_id != self.doc.file_version_id]

    def header_parts(self, ctx, *, places=None):
        found = set()
        for sheet in Table(ctx).find_sheets("特殊特性清单"):
            end = required_section(sheet, "特殊特性区").resolved.header_row
            if end < 2:
                continue
            for cell in sheet.scan_non_empty(row_min=1, row_max=end - 1, col_min=1, col_max=sheet.ws.max_column):
                raw = str(cell.value() or "").strip()
                label, _, inline = re.sub(r"[:：]\s*\n", "\n", raw).replace("：", ":").partition(":")
                if not number_label(label):
                    continue
                at, value = LabelBinding(inline.strip() or None).located(sheet, cell)
                if not any(bind_label(value, group) for group in HEADER_FIELDS.values()):
                    values = labelled_number(value)
                    found |= values
                    if values and places is not None:
                        places.append((sheet, at.row_index, at.col_index))
        return found

    def own_part(self, ctx: RuleContext) -> tuple[str | None, str]:
        """(this part number, how it was found): the list's labelled header, its only per-row part, else the one
        part number the other submitted (not reference) originals and the same-round drawings state."""
        self.identity_places.clear()
        header_places: list[tuple] = []
        header = self.header_parts(ctx, places=header_places)
        if len(header) == 1:
            self.identity_places.extend(header_places)
            return next(iter(header)), "清单表头零件号"
        if len(header) > 1:
            return None, f"清单表头写有多个零件号{'、'.join(sorted(header))}，不能确定本件号"
        rows = list_rows(ctx)
        per_row = set().union(*(row_numbers(row, columns) for _title, row, columns in rows if "零件" in columns)) if rows else set()
        if len(per_row) == 1 and all(row_numbers(row, columns) for _title, row, columns in rows if "零件" in columns):
            self.identity_places.extend((row.ws, row.row_index, columns["零件"].header_col) for _, row, columns in rows if "零件" in columns)
            return next(iter(per_row)), "清单各行零件号"
        stated = self.batch_parts()
        # A number no row of the mixed list writes selects none of its rows: the originals then do not settle this part.
        if len(stated) == 1 and (not per_row or stated <= per_row):
            return next(iter(stated)), "同批次其他提交文件写明的零件号"
        # A row's existence cannot break a tie between contradictory submitted originals.
        found = "、".join(sorted(header | per_row)) or "无"
        others = "、".join(sorted(stated)) or "无"
        absent = "，清单中没有该号的行" if len(stated) == 1 else ""
        return None, f"清单为多件号混装（读到{found}），同批次其他提交文件写明的零件号为{others}{absent}，不能确定本件号"

    def identity_sets(self, ctx: RuleContext) -> tuple[set[str], set[str], list[str], bool]:
        """Candidate IDs of the list, the exact IDs read on the references, their descriptions, and whether a reference ID stayed unread.

        An unread reference cannot undo a mismatch the resolved references already prove."""
        rows = list_rows(ctx)
        self.row_id_places.clear()
        self.peer_id_places.clear()
        listed: set[str] = set()
        for _title, row, columns in rows:
            if "零件" in columns:
                values = row_numbers(row, columns)
                listed.update(values)
                if values:
                    self.row_id_places.append((row.ws, row.row_index, columns["零件"].header_col))
        seen: list[str] = []
        peers: set[str] = set()
        unread = False
        for plan in self.peers("E12"):
            with self.tables.reading(plan, PGQP1_LAYOUTS, ("PGQP1",)):
                sheets = Table(ctx).find_sheets("PGQP1")
                located = [(sheet, at, labelled_number(value)) for sheet in sheets for value, at in labelled_cells(sheet, ("Part No/零件号",))]
                numbers = set().union(*(nums for _, _, nums in located))
                if len(numbers) == 1:
                    self.peer_id_places.extend((sheet, at.row_index, at.col_index) for sheet, at, nums in located if nums)
            if len(numbers) != 1:
                unread = True
                continue
            peers |= numbers
            seen.append(f"PGQP1“{original_name(plan)}”表头件号{next(iter(numbers))}")
        for item, typed in self.drawings():
            try:
                kind, numbers, _basis = self.drawing_identity(item, typed)
            except ReadAbort as stop:
                if stop.failed:
                    raise
                unread = True
                continue
            if kind == "other":
                continue
            if kind == "open" or len(numbers) != 1:
                unread = True
                continue
            peers |= numbers
            seen.append(f"图纸“{original_name(item)}”{_basis}{next(iter(numbers))}")
        return listed, peers, seen, unread

    def drawing_identity(self, item, typed):
        """A PDF drawing's identity from its first page's title block."""
        path = Path(str(item.file_url))
        if path.suffix.lower() != ".pdf":
            return "open", set(), "未读取该格式的图纸"
        pages = drawing_pages(item, read_image=transcribe_field, witness=self.tables.reads.record, cache=self.drawing_cache, limit=1)
        kind, numbers, where, field = drawing_identity(pages)
        if kind == "parts_list":
            return "other", set(), "零件清单，不是零件图"
        if kind == "drawing":
            return "drawing", numbers, f"首页{field}"
        return "open", set(), f"首页未确认零件图的零件号：{where}"

    def batch_parts(self) -> set[str]:
        return set().union(*self.stated_parts().values())

    def stated_parts(self, *, below: bool = False) -> dict[str, set[str]]:
        """Original name -> the part numbers it writes, for every other submitted original and same-round drawing.
        ``below`` (``written_parts``) only to say what each file writes, never to settle this part."""
        if self.batch is None:
            return {}
        if self.batch.unavailable_files:
            raise unable("同批存在未能读取的提交资料，不能据其余文件确定混装清单的本件号。")
        found: dict[str, set[str]] = {}
        warrants = {item.audit_id for item in self.batch.get_files_by_type("零件提交保证书")}
        for item in self.batch.by_audit_id.values():
            if item.audit_id == self.doc.file_version_id or (item.file_metadata or {}).get("role") == "reference":
                continue
            if item.audit_id in warrants and Path(item.file_url).suffix.lower() in {".xls", ".pdf"}:
                from audit.checker_lib.uaes.resources.warrant import IDENTITY
                from audit.checker_lib.uaes.warrant import WarrantFacts
                from audit.tools.form_fields import filled as read_filled

                warrant = WarrantFacts(Original(version_of(item), Path(item.file_url)), self.batch, item)
                field = read_filled(warrant.transcription().get("customer_part_number") or {}, IDENTITY["customer_part_number"], blank=HOLLOW, empty=PLACEHOLDERS)
                if field.satisfied is None:
                    raise unable("同批保证书的客户零件号未读清，不能据其余资料选择本件号。")
                value = field.value
                if value and (numbers := labelled_number(value)):
                    warrant.note("customer_part_number", value)
                    sources = warrant.sources_for("customer_part_number")
                    if not sources:
                        raise unable("同批保证书的客户零件号没有原件位置，不能据其余资料选择本件号。")
                    self.tables.reads.include(sources)
                    for number in numbers:
                        self.stated_sources.setdefault(number, []).extend(sources)
                        self.stated_written.setdefault(number, value)
                    found.setdefault(original_name(item), set()).update(numbers)
                continue
            try:
                for number, place, written in written_parts(str(item.file_url), below=below):
                    version = str((item.file_metadata or {}).get("file_version_id") or item.audit_id)
                    self.stated_sources.setdefault(number, []).append(self.tables.reads.record(place, written, version))
                    self.stated_written.setdefault(number, written)
                    found.setdefault(original_name(item), set()).add(number)
            except Exception as exc:
                raise unable("同批提交文件的件号证据读取失败，不能据其余文件选择本件号。") from exc
            if below:
                # Saying what each file writes: also the part number that file's own checker takes as its part (a
                # PFMEA's header, an MSA plan's rows), read as that checker reads it.
                for number, source in _typed_parts(item, self.batch):
                    self.tables.reads.include((source,))
                    self.stated_sources.setdefault(number, []).append(source)
                    self.stated_written.setdefault(number, number)
                    found.setdefault(original_name(item), set()).add(number)
        # A same-round drawing, also one submitted for comparison, states its part number in its title block: the
        # 物料编号/零件号 field, or its 图号 without that field (product owner, 2026-12-03). A parts list states none.
        for item, typed in self.drawings():
            kind, numbers, basis = self.drawing_identity(item, typed)
            if kind == "drawing":
                found.setdefault(original_name(item), set()).update(numbers)
            elif kind == "open" and typed:
                raise unable(f"同批图纸“{original_name(item)}”的物料编号未能读出（{basis}），不能据其余文件确定混装清单的本件号。")
        return found

    def written(self, number: str) -> str:
        """A part number another file states, as that file writes it."""
        return self.stated_written.get(number, number)

    def part_rows_question(self, ctx: RuleContext, fields: Sequence[tuple[str, tuple[str, ...]]]) -> tuple[FactQuestion, ...]:
        """What the SQE settles when this list's rows mix part numbers no submitted original settles: whether the rows
        of the part submitted (a fact of the batch, not asked here) are filled. What the checker read of ``fields``
        (label, its columns) is said per part number, and a number another file writes that no row does, so the answer
        is this clause's conclusion without the SQE checking the rows again. At the list's rows, from the part column
        across those fields' columns; none without one in a workbook, when the rows write fewer than two part numbers,
        or when the question would be too long."""
        from audit.checker_lib.uaes.diagnostic_sites import native_range_site

        listed = [(row, columns) for _title, row, columns in list_rows(ctx) if "零件" in columns]
        numbered = [(row, columns, numbers) for row, columns in listed if (numbers := row_numbers(row, columns))]
        if not numbered:
            return ()
        # Asked only of a list whose rows write several part numbers; otherwise this part is unsettled for another
        # reason (several in the header, rows left blank), which the clause's own words say.
        numbers = sorted({number for _row, _columns, written in numbered for number in written})
        if len(numbers) < 2:
            return ()
        ws = numbered[0][0].ws
        here = [(row, columns) for row, columns in listed if row.ws is ws]
        first_columns = here[0][1]
        present = [(label, [first_columns[column] for column in names if column in first_columns]) for label, names in fields]
        spans = [first_columns["零件"].header_col, *(column.header_col for _label, found in present for column in found)]
        version = ctx.version_for_worksheet(ws)
        site = native_range_site(self.tables.originals[version][0], ws.title, min(row.row_index for row, _ in here), min(spans), max(row.row_index for row, _ in here), max(spans))
        if site is None:
            return ()
        self.tables.reads.include((site,))
        # What was read, per part number as each row writes it: its rows and, of the fields the list has, the blank ones.
        checked = [label for label, found in present if found]
        absent = [label for label, found in present if not found]
        by_part: dict[str, list[tuple[int, list[str]]]] = {}
        for row, columns, written in numbered:
            if row.ws is not ws:
                continue
            blank = [label for label, names in fields if label in checked and not any(filled(row, name, columns) for name in names)]
            by_part.setdefault("、".join(sorted(written)), []).append((row.row_index, blank))
        unnumbered = sorted(row.row_index for row, columns in here if not row_numbers(row, columns))

        def span(lines: list[int]) -> str:
            if len(lines) == 1:
                return f"第{lines[0]}行"
            return f"第{lines[0]}～{lines[-1]}行" + ("" if lines[-1] - lines[0] + 1 == len(lines) else "间")

        said_parts = []
        for number, found in sorted(by_part.items())[:8]:
            lines = [line for line, _blank in found]
            gaps = [(line, blank) for line, blank in found if blank]
            text = f"{number}的{len(lines)}行（{span(lines)}）"
            if not gaps:
                text += "都填了"
            else:
                text += "中，" + "，".join(f"第{line}行的{'、'.join(blank)}" for line, blank in gaps[:3]) + (f"等{len(gaps)}行" if len(gaps) > 3 else "") + "空着"
            said_parts.append(text)
        facts = f"清单{'没有' + '、'.join(f'“{label}”' for label in absent) + '列；' if absent else ''}按零件号分开读到（{'、'.join(checked)}）：" + "；".join(said_parts)
        facts += f"；另有{len(by_part) - 8}个零件号的行" if len(by_part) > 8 else ""
        facts += f"；另有{len(unnumbered)}行（{span(unnumbered)}）没写零件号" if unnumbered else ""
        # Which number is submitted is a fact of the batch, the same for every list: not asked here. What this list's
        # rows of that number say is: a number another file writes and no row does is said too, its rows none.
        try:
            stated = self.stated_parts()
        except ReadAbort:
            stated = {}
        files: dict[str, list[str]] = {}
        for name, written in sorted(stated.items()):
            for number in sorted(written):
                if number not in numbers:
                    files.setdefault(number, []).append(name)
        # A batch may write scores of part numbers: a few are named, the rest counted (a question is short).
        unlisted = (
            f"没有{self.written(number)}的行（{'、'.join(f'《{name}》' for name in names[:2])}{f'等{len(names)}份' if len(names) > 2 else ''}写的零件号）"
            for number, names in sorted(files.items())[:3]
        )
        facts += "；" + "；".join(unlisted) if files else ""
        prompt = facts + f"。按本次送审的零件号，这份清单该零件号的行是否都填了{'、'.join(checked)}？"
        if len(prompt) > PROMPT_LIMIT:
            return ()
        return (FactQuestion(file_version_id=version, field="part-rows", prompt=prompt, answer_type="text", locator=site.locator),)

    def scoped(self, ctx: RuleContext) -> tuple[str, list[tuple[str, Any, dict]], str]:
        part, how = self.own_part(ctx)
        if part is None:
            if reason := self.unreadable():
                raise unable(f"{reason}，尚不能确定本件号，需人工复核。")
            raise unable(f"{how}，尚不能按本件号过滤行范围，需人工复核。")
        rows = list_rows(ctx)
        if incomplete_part_rows(rows):
            raise unable(f"按本件号{part}过滤时，有行的件号为空或不能唯一读取，范围尚不完整，交人工复核。")
        kept = [(title, row, columns) for title, row, columns in rows if "零件" not in columns or row_numbers(row, columns) == {part}]
        scope = f"按本件号{part}过滤（本件号取自{how}），参与判定{len(kept)}行"
        # A list stating its one part in the header, with no part column in the body: every body row is this
        # part's row, judged as usual, and the supplier is reminded to add the column.
        if how == "清单表头零件号" and rows and not any("零件" in columns for _title, _row, columns in rows):
            scope += NO_PART_COLUMN
        return part, kept, scope

    def plan_marks(self, part, wanted):
        """Only evidence of the same part, characteristic and requirement can revoke the ordinary-row exemption."""
        group = self.batch
        marked, pending = {}, set()
        if not group or not wanted:
            return marked, pending
        titles = PpapDocumentType.CONTROL_PLAN.value
        terms = (*titles, "U08")
        if any(not kind or counterpart_kind_matches(kind, terms, customer="UAES") for kind in group.unavailable_files.values()):
            pending.update(wanted)
        typed = {item.audit_id for items in group.by_doc_type.values() for item in items}
        plans = {item.audit_id for kind, items in group.by_doc_type.items() if counterpart_kind_matches(kind, terms, customer="UAES") for item in items}
        for item in group.by_audit_id.values():
            if item.audit_id == self.doc.file_version_id or item.audit_id in typed - plans:
                continue
            path = str(item.file_url)
            metadata = item.file_metadata or {}
            version = str(metadata.get("file_version_id") or item.audit_id)
            try:
                if Path(path).suffix.lower() not in {".xlsx", ".xlsm", ".xls"}:
                    pending.update(wanted)
                    continue
                facts = NativeFacts(path, version, self.tables.reads.record)
                if item.audit_id not in plans and not source_title_location(facts.data, titles):
                    continue  # An untyped attachment is not a control plan just because it cites one.
                ids = list(labelled_parts(path))
                numbers = {number for number, _ in ids}
                if numbers and part not in numbers:
                    for other, place in ids:
                        facts.witness(place, other, version)
                    continue
                if numbers != {part}:
                    pending.update(wanted)
                    continue
                read_plan_marks(facts, ids, wanted, marked, pending)
            except (OSError, ValueError, BadZipFile, MissingFact, UnknownFact):
                pending.update(wanted)
        return marked, pending
