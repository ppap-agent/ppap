"""UAES U12 clause checks."""

from __future__ import annotations

import re
import unicodedata
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple
from zipfile import BadZipFile

from documents.files.text_rows import page_scanned

from audit.checker_lib.excel_agent import rule
from audit.checker_lib.source_facts import MissingFact, UnknownFact
from audit.checker_lib.uaes.control_plan import _independent_name, _spec_key
from audit.checker_lib.uaes.excel import UaesExcelAgent
from audit.checker_lib.uaes.materials import drawing_pages, layout_id
from audit.checker_lib.uaes.native import NativeFacts, header
from audit.checker_lib.uaes.resources import combine, control_plan
from audit.checker_lib.uaes.resources import special_list as resources
from audit.checker_lib.uaes.tables import sheet_extent
from audit.engine.rule_engine import Decision, GuardStop, RuleContext, Sheet, Table
from audit.engine.rule_engine.context import unable
from audit.engine.rule_engine.contracts import ColumnModel, SectionModel, SheetModel
from audit.engine.rule_engine.excel_ops import DefaultExcelOps
from audit.kinds import PpapDocumentType
from audit.tools.batch import candidate_files, counterpart_kind_matches, original_name
from audit.tools.compare import compact
from audit.tools.locate import source_title_location

_NAMES = ("特性名称", "过程特性名称")


def characteristic_rows(agent: UaesExcelAgent, ctx: RuleContext) -> list[tuple[str, Any, dict]]:
    """(sheet title, row, resolved columns) of every row that numbers, names or values a characteristic."""
    found = []
    for sheet in Table(ctx).find_sheets("特殊特性清单", on_missing=Decision.IGNORE):
        section = agent.section(sheet, "特殊特性区")
        columns = section.columns(optional=("特性编号", "零件", *_NAMES, "特性值", "特性类别"))
        for row in section.rows_from(columns):
            found.append((sheet.title, row, columns))
    return found


def filled(row, name: str, columns: dict) -> bool:
    return name in columns and bool(compact(row.value(name)))


_ORDINARY = {"", "/"}


_SAFETY = {"cc", "sc/1", "1", "s", "★", "安全", "关键"}


_MAJOR = {"sc", "sc/2", "2", "d", "f", "重要", "主要", "跑道框"}


_KNOWN = _SAFETY | _MAJOR | {"yc", "ys", "3", "5"}


_TOKEN = re.compile(r"sc/[12]|安全|关键|重要|主要|跑道框|[a-z]+|\d+|[^\s,，、;；/]")


_SERIAL = re.compile(r"^\s*\d+(?:\s*-\s*\d+)?\s*[#＃]\s*(?:-\s*\d+)?")


_CODE = r"(?:[1235sdf]|cc|sc(?:/[12])?|yc|ys|★)"


_CLASS_SUFFIX = re.compile(rf"(?<=[一-鿿\s,，、]){_CODE}(?:[\s,，、]+{_CODE})*\s*(?=[（(]|$)", re.I)


# The header fields SCL:1 names, by the labels the lists write them under.
HEADER_FIELDS = {
    "零件号": ("零件号", "零件编号", "物料编号", "partno", "partnumber", "产品件号", "code"),
    "零件名称": ("零件名称", "产品名称", "物料名称", "partname", "name"),
    "版次或日期": ("版次", "版本", "rev", "日期", "date"),
    "编制人": ("编制", "prepared", "madeby", "编制人"),
}


def _norm(value: Any) -> str:
    return "".join(unicodedata.normalize("NFKC", "" if value is None else str(value)).split()).casefold()


def mark_tokens(value: Any) -> list[str]:
    """The class codes a mark writes; codes side by side are separated by commas or spaces alike ("3 5" is 3 and 5)."""
    text = ",".join(unicodedata.normalize("NFKC", "" if value is None else str(value)).split())
    return _TOKEN.findall(_norm(text).replace("／", "/"))


def mark_class(value: Any) -> frozenset[str]:
    return frozenset("安全/关键级" if token in _SAFETY else "重要/主要级" if token in _MAJOR else token for token in mark_tokens(value))


def characteristic_name(value: Any) -> str:
    text = unicodedata.normalize("NFKC", "" if value is None else str(value)).split("\n")[0]
    return _norm(_CLASS_SUFFIX.sub("", _SERIAL.sub("", text).strip()))


def self_declared_class(value: Any) -> str:
    """The class a numbered name writes after itself: "3#孔径  3,5" is 3,5."""
    text = unicodedata.normalize("NFKC", "" if value is None else str(value))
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
    text = _norm(text).replace("×", "x")
    text = re.sub(r"[φø⌀∅]", "φ", text)
    return re.sub(r"\+(\d+(?:\.\d+)?)/-\1(?![\d.])", r"±\1", text)


class Feature(NamedTuple):
    where: str
    name: str
    spec: str
    mark: str
    position: str = ""


class Sight(NamedTuple):
    page: int
    bbox: tuple[float, ...]  # PDF points
    tile: int
    reading: int
    feature: Feature
    frame: tuple[float, ...]  # the associated dimension, not a neighbouring stacked frame
    native: bool
    located: bool


_NULL_TXT = {"type": ["string", "null"]}


_DRAWING_PROMPT = (
    "转写零件图纸裁片中所有带特性类别小框/旗标的实际尺寸或形位公差，不含图例或标题栏示例。只转写原件，不做审核。"
    "bbox 仅框住该特性旁的类别小框/旗标，frame 只框住与该标记相连的尺寸或形位框，不含标记，切勿借上下相邻框的标识。两框都按本裁片从左上到右下的[x0,y0,x1,y1]千分坐标；两处相同尺寸须分别列出。"
    "dimension 保留数量、尺寸、公差、形位符号及完整有序基准，如 4X 位置度 Φ0.1 A-B G。"
    "name 单独转写该特性的文字名称或形位框首格符号（⌖写位置度），不得用基本尺寸、公差数字、序号、类别或位置代替名称。"
    "mark 原样转写类别码；view 原样转写该视图或区域；若裁片截断或不确定字段写null，明确原处没写名称才写空串。"
    "complete 仅当本裁片覆盖范围中的标记均已逐一读清时为 true。"
)


_DRAWING_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items", "complete"],
    "properties": {
        "complete": {"type": "boolean"},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["bbox", "frame", "dimension", "name", "mark", "view"],
                "properties": {
                    **{key: {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4} for key in ("bbox", "frame")},
                    "dimension": _NULL_TXT,
                    "name": _NULL_TXT,
                    "mark": _NULL_TXT,
                    "view": _NULL_TXT,
                },
            },
        },
    },
}


def same_box(a, b):
    """Two proposed locations for the actual mark frame, not two sightings of the same tolerance in a tile."""
    w, h = min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return False
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - w * h
    return w * h / union >= 0.5


def page_box(box, coords):
    if not isinstance(coords, list) or len(coords) != 4 or not all(isinstance(i, (int, float)) for i in coords):
        return ()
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
    name, spec = characteristic_name(feature.name), tolerance_key(feature.spec)
    # A number or dimension repeated in the name field is not an independent name.
    if not re.search(r"[a-z一-鿿]", name) or tolerance_key(name) == spec:
        name = ""
    return (name, spec)


def transcription(feature):
    # On one original "SC/1" and "CC" are competing transcriptions, even though they are the same *level* across originals.
    return _norm(feature.name), tolerance_key(feature.spec), tuple(mark_tokens(feature.mark)), _norm(feature.position)


def pair(feature, peers):
    """Two independent keys first; a source region or process position can only resolve a remaining tie."""
    name, spec = pair_keys(feature)
    pos = _norm(feature.position)
    if not name or not spec:
        return []
    hits = [i for i, p in enumerate(peers) if pair_keys(p) == (name, spec)]
    if len(hits) > 1 and pos:
        exact = [i for i in hits if _norm(peers[i].position) == pos]
        if len(exact) == 1 and all(_norm(peers[i].position) for i in hits):
            return exact
    return hits


def valid_mark(mark):
    tokens = mark_tokens(mark)
    return bool(tokens) and all(token in _KNOWN for token in tokens)


def described(f):
    return f"{f.where} 名称“{f.name}”、规格“{f.spec}”、类别“{f.mark}”" + (f"、区域/工序“{f.position}”" if f.position else "")


def source_numbers(value):
    # A labelled reference may carry a longer material number; its suffix is significant.
    return set(re.findall(r"(?<![0-9A-Z])F[0-9A-Z]{9,}(?![0-9A-Z])", unicodedata.normalize("NFKC", str(value or "")).upper().replace(" ", "")))


_REVISION_LABEL = re.compile(r"改版理由|revisionreason|修改说明|修订说明|变更履历")


def carries_pictures(path: str) -> bool:
    """Whether a workbook original holds any picture or drawing; an .xls is not inspected and may hold one."""
    if not path.lower().endswith((".xlsx", ".xlsm")):
        return True
    with zipfile.ZipFile(path) as archive:
        return any(name.startswith(("xl/media/", "xl/drawings/", "xl/embeddings/")) for name in archive.namelist())


def _pgqp1_document(models: Any) -> tuple:
    """The PGQP1 important characteristic list as the UAES PGQP1 resource declares it."""
    rows, columns = models.WHOLE_SHEET_ROWS, models.WHOLE_SHEET_COLS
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


_PGQP1 = SimpleNamespace(DOCUMENT=_pgqp1_document(resources), PDF_SPECS=(resources.STITCHED, resources.PER_PAGE))


_PART = re.compile(r"(?<![A-Za-z0-9_.-])[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?(?![A-Za-z0-9_.-])")


_NUMBER_LABELS = {"零件号", "零件编号", "物料编号", "产品件号", "partno", "partnumber", "code"}


_COMBINED_LABELS = {"产品名称", "零件名称", "name", "partname"}


def number_label(value, *, combined=False):
    tokens = {_norm(x).rstrip(":.") for x in re.split(r"[/／\n]+", str(value or "").strip())} - {""}
    return bool(tokens & _NUMBER_LABELS) and tokens <= (_NUMBER_LABELS | _COMBINED_LABELS if combined else _NUMBER_LABELS)


def parts_in(value: Any) -> set[str]:
    """A written composite Name/Code can contain a part and a name; retain whole, case-sensitive ID atoms."""
    raw = str(value or "").strip()
    if not raw:
        return set()
    if re.fullmatch(r"F\s*[0-9][0-9A-Za-z]*(?:[ \t]+[0-9A-Za-z]+)+", raw):
        return {"".join(raw.split())}
    return {token for token in _PART.findall(raw) if any(c.isdigit() for c in token)}


def labelled_number(value) -> set[str]:
    raw = str(value or "").strip()
    if raw.upper() in {"", "-", "/", "N/A", "NONE", "TBD"}:
        return set()
    # In a dedicated part-number field the whole atom is the identity, including case, suffix and punctuation.
    if re.fullmatch(r"[A-Za-z0-9]+(?:[-./_][A-Za-z0-9]+)*", raw):
        return {raw}
    if re.fullmatch(r"F\s*[0-9][0-9A-Za-z]*(?:[ \t]+[0-9A-Za-z]+)+", raw):
        return {"".join(raw.split())}
    return set()


def row_numbers(row, columns):
    field = columns["零件"]
    label = row.ws.cell(row.section.header_row, field.header_col).value
    return (labelled_number if number_label(label) else parts_in)(row.value("零件"))


def list_rows(agent: Any, ctx: RuleContext) -> list[tuple[str, Any, dict]]:
    """The characteristic rows, without a change-history block that sits under the table (V040 writes its records
    above their own label row "序号No. 改版理由Revision reason 日期Date …")."""
    rows = characteristic_rows(agent, ctx)
    kept = []
    for title, row, columns in rows:
        sheet = row.ws
        label = None
        for line in range(row.row_index, min(sheet.max_row, row.row_index + 8) + 1):
            if any(_REVISION_LABEL.search(_norm(cell.value)) for cell in sheet[line] if cell.value is not None):
                label = line
                break
        if label is not None and all(any(cell.value not in (None, "") for cell in sheet[line]) for line in range(row.row_index, label)):
            continue
        # The resolver can see a cover field above the table. Only a label in the actual column header
        # makes this a per-row part number (a serial column beneath a Part No. cover field is not one).
        if "零件" in columns and not number_label(sheet.cell(row.section.header_row, columns["零件"].header_col).value, combined=True):
            columns = {k: v for k, v in columns.items() if k != "零件"}
        kept.append((title, row, columns))
    return kept


def labelled_parts(path: str):
    """Yield a written value together with its original location; never span PDF pages/blocks to find a value."""
    suffix = Path(path).suffix.lower()
    if suffix == ".pdf":
        import fitz

        with fitz.open(path) as document:
            for page in document:
                for *bounds, block, _number, kind in page.get_text("blocks"):
                    if kind != 0:
                        continue
                    lines = block.splitlines()
                    for n, line in enumerate(lines):
                        label, _, inline = line.replace("：", ":").partition(":")
                        if number_label(label) and _norm(label) != "code":
                            value = inline.strip() or (lines[n + 1].strip() if n + 1 < len(lines) else "")
                            for number in labelled_number(value):
                                yield number, {"kind": "pdf_region", "page": page.number + 1, "bbox": bounds}
        return
    if suffix not in {".xlsx", ".xlsm", ".xls"}:
        return
    from audit.checker_lib.excel import load_workbook_auto

    book, ops = load_workbook_auto(path), DefaultExcelOps()
    for sheet in book.worksheets:
        positions = ops.iter_filled_cell_positions(sheet, row_min=1, row_max=sheet.max_row, col_min=1, col_max=sheet.max_column)
        for r, c in positions:
            cell = sheet.cell(r, c)
            text = str(cell.value or "").strip()
            # Bilingual labels often print a colon after each language.
            label, _, inline = re.sub(r"[:：]\s*\n", "\n", text).replace("：", ":").partition(":")
            if not number_label(label) or _norm(label) == "code":
                continue
            source = cell
            if not inline.strip():
                merge = ops.get_detailed_merge_info(sheet, r, c)
                edge = merge.max_col if merge else c
                if edge >= sheet.max_column:
                    continue
                source = sheet.cell(r, edge + 1)
            for number in labelled_number(inline.strip() or source.value):
                yield number, {"kind": "xlsx_cell", "sheet": sheet.title, "cell": source.coordinate}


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
                if m.get("state") == "known" and _norm(tag) in _ORDINARY and (tag or facts.format != ".xls"):
                    continue
                if not complete or key not in candidates or not (tokens := set(mark_tokens(tag))) or not tokens <= _KNOWN:
                    pending.update(candidates)
                    continue
                marked[key] = f"控制计划“{table['id']}”第{r}行同一特性标为“{tag}”"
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
    return combine((sheets, sections, columns), _PGQP1.DOCUMENT)


class UaesSpecialCharacteristics(UaesExcelAgent):
    """The reader and clause checks of this document type."""

    # Tables of spreadsheets and PDFs; a Word original has no table this reader can load.
    SUPPORTED_EXTENSIONS = frozenset({".xlsx", ".xls", ".xlsm", ".pdf"})

    # Leaves bind each clause to its method by the clause's own ID; every cell read is evidence.
    SOURCE_CLAUSE_IDS = True

    DOCUMENT_MODULE = resources

    def unreadable(self) -> str | None:
        if self.untabled():
            return "PDF原件未能读出表格"
        if pages := self.unread_pages():
            return f"原件第{'、'.join(map(str, pages))}页没有文字层"
        return None

    def drawings(self):
        """A4 is no less eligible than A0. Positive form identification excludes unrelated untyped PDFs."""
        if not self.group_context:
            return []
        known = {}
        for kind, items in self.group_context.by_doc_type.items():
            if kind and _norm(kind) not in {"unknown", "未知"}:
                for item in items:
                    known[item.audit_id] = known.get(item.audit_id, False) or bool(re.search(r"图纸|图样|drawing", str(kind), re.I))
        return [
            (item, known.get(item.audit_id, False))
            for item in self.group_context.by_audit_id.values()
            if item.audit_id != self.audit_file.audit_id and (known.get(item.audit_id) or (item.audit_id not in known and Path(str(item.file_url)).suffix.lower() == ".pdf"))
        ]

    def drawing_marks(self, item):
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
                words[p] = page.get_text("words")
                nc, nr = max(1, round(page.rect.width / 850)), max(1, round(page.rect.height / 800))
                w, h = page.rect.width / nc, page.rect.height / nr
                pad = 0.06 * max(w, h)
                for r in range(nr):
                    for c in range(nc):
                        box = fitz.Rect(c * w - pad, r * h - pad, (c + 1) * w + pad, (r + 1) * h + pad) & page.rect
                        image = page.get_pixmap(dpi=min(220, max(1, int(2400 * 72 / max(box.width, box.height)))), clip=box).tobytes("png")
                        for k in (1, 2):
                            jobs.append((p, r * nc + c + 1, k, box, image))

        def read(job):
            p, tile, k, box, image = job
            try:
                return self.transcribe(image, _DRAWING_PROMPT, _DRAWING_SCHEMA, f"{docname} p{p}块{tile}读取{k}"), ""
            except GuardStop as stop:
                return None, stop

        errors = 0
        for job in jobs:
            p, tile, k, box, _image = job
            result, why = read(job)
            at = f"{docname} p{p}块{tile}读取{k}"
            if result is None:
                errors += why.decision == Decision.ERR
                pending.append(f"{at}未取得转写：{why.message}")
                continue
            if result.get("complete") is not True:
                pending.append(f"{at}覆盖未核全")
            for e in result.get("items") or []:
                b, frame = (page_box(box, e.get(key)) for key in ("bbox", "frame"))
                if not b:
                    pending.append(f"{at}有未定位标记")
                    continue
                where = f"{docname} p{p} 框{b}"
                f = Feature(where, str(e.get("name") or "").strip(), str(e.get("dimension") or "").strip(), str(e.get("mark") or "").strip(), str(e.get("view") or "").strip())
                # A null/incomplete label/unknown mark at a real location also invalidates other reads there.
                located = all(e.get(key) is not None for key in ("dimension", "name", "mark")) and valid_mark(f.mark) and attached(b, frame)
                native = False
                if located:
                    native_mark, native_spec = native_at(b, words[p]), tolerance_key(native_at(frame, words[p]))
                    agrees = mark_tokens(native_mark) == mark_tokens(f.mark)
                    if valid_mark(native_mark) and not agrees:
                        located = False
                    native = bool(f.name and f.spec and agrees and native_spec in {tolerance_key(f.spec), tolerance_key(f.name + f.spec)} and characteristic_name(f.name) in native_spec)
                sights.append(Sight(p, b, tile, k, f, frame, native, located))
        if jobs and errors == len(jobs):
            raise GuardStop(Decision.ERR, "图纸原件转写请求均失败，尚未取得业务结论。")
        groups = []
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
                self.legacy().witness(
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
                    version,
                    visual=True,
                )
            if stable:
                confirmed.append(first.feature)
            else:
                pending.append(f"{first.feature.where} 同一标记的位置、名称、规格或类别未稳定读实（块/轮{passes}）")
        return confirmed, pending

    def pgqp_rows(self, ctx, sheet, plan):
        section = self.section(sheet, "重要特性区")
        cols = section.columns(optional=("特性项目", "特殊特性", "测量设备", "规格公差", "位置"))
        result, pending = [], []
        if not {"特性项目", "特殊特性"} <= cols.keys():
            return [], [f"PGQP1“{original_name(plan)}”重要特性表未定位"]
        for row in section.rows_from(cols):
            source = f"PGQP1“{original_name(plan)}”{sheet.title}!{row.row_index}"
            name, mark = str(row.value("特性项目") or "").strip(), str(row.value("特殊特性") or "").strip()
            if _norm(name) in {"items/项目", "项目", "items"}:
                continue
            if not name and not mark:
                continue
            if not valid_mark(mark):
                pending.append(f"{source}未读实该行的分类符号（原值“{mark}”），不作已配对项")
                continue
            spec = str(row.value("规格公差") or "").strip() if "规格公差" in cols else ""
            pos = str(row.value("位置") or "").strip() if "位置" in cols else ""
            if not spec and "规格公差" not in cols:
                # No located field does not establish that the original has no specification (e.g. embedded graphic).
                pending.append(f"{source}“{name}”类别“{mark}”已读，独立的规格公差值未定位，未按名称单键配对")
                continue
            places = [cols[c].header_col for c in ("特性项目", "规格公差", "特殊特性", "位置") if c in cols]
            coords = [row.ws.cell(row.row_index, col).coordinate for col in places]
            source = f"PGQP1“{original_name(plan)}”{sheet.title}!{'/'.join(coords)}"
            if len(result) < 2:
                for col in places:
                    self.cite(row.ws, row.row_index, col)
            result.append(Feature(source, name, spec, mark, pos))
        return result, pending

    _pgqp1 = _PGQP1

    EXTRA_RESOURCE = _list_resource()

    def header_parts(self, ctx):
        found = set()
        for sheet in Table(ctx).find_sheets("特殊特性清单", on_missing=Decision.IGNORE):
            end = self.section(sheet, "特殊特性区").resolved.header_row
            if end < 2:
                continue
            for cell in sheet.scan_non_empty(row_min=1, row_max=end - 1, col_min=1, col_max=sheet.ws.max_column):
                raw = str(cell.value() or "").strip()
                label, _, inline = re.sub(r"[:：]\s*\n", "\n", raw).replace("：", ":").partition(":")
                if not number_label(label):
                    continue
                adjacent = None if inline.strip() else cell.find_right(max_offset=8)
                found |= labelled_number(inline.strip() or (adjacent.value() if adjacent else ""))
        return found

    def own_part(self, ctx: RuleContext) -> tuple[str | None, str]:
        """(this part number, how it was found): the list's labelled header, its only per-row part, else the one
        part number the other submitted (not reference) originals of this round state."""
        header = self.header_parts(ctx)
        if len(header) == 1:
            return next(iter(header)), "清单表头零件号"
        if len(header) > 1:
            return None, f"清单表头写有多个零件号{'、'.join(sorted(header))}，不能确定本件号"
        rows = list_rows(self, ctx)
        per_row = set().union(*(row_numbers(row, columns) for _title, row, columns in rows if "零件" in columns)) if rows else set()
        if len(per_row) == 1 and all(row_numbers(row, columns) for _title, row, columns in rows if "零件" in columns):
            return next(iter(per_row)), "清单各行零件号"
        stated = self.batch_parts()
        if len(stated) == 1:
            return next(iter(stated)), "同批次其他提交文件写明的零件号"
        # A row's existence cannot break a tie between contradictory submitted originals.
        found = "、".join(sorted(header | per_row)) or "无"
        others = "、".join(sorted(stated)) or "无"
        return None, f"清单为多件号混装（读到{found}），同批次其他提交文件写明的零件号为{others}，不能确定本件号"

    def unchosen_mismatch(self, ctx: RuleContext) -> str | None:
        """SCL:3 without a determinable part number of a mixed list: the reason the cross-source check fails whichever part
        is chosen (product owner, 2026-11-24: judge the mismatch, never pick a part), with every file's own numbers;
        None while any source's number is unread or one number could still match them all."""
        rows = list_rows(self, ctx)
        listed = set().union(*(row_numbers(row, columns) for _title, row, columns in rows if "零件" in columns)) if rows else set()
        seen: list[str] = []
        peers: set[str] = set()
        for plan in self.batch_files("E12"):
            with self.reading(ctx, plan, self._pgqp1):
                sheets = Table(ctx).find_sheets("PGQP1", on_missing=Decision.IGNORE)
                numbers = set().union(*(source_numbers(v) for sheet in sheets for v in self.labelled(sheet, ("Part No/零件号",))))
            if len(numbers) != 1:
                return None
            peers |= numbers
            seen.append(f"PGQP1“{original_name(plan)}”表头件号{next(iter(numbers))}")
        for item, typed in self.drawings():
            try:
                kind, numbers, _basis = self.drawing_identity(item, typed)
            except GuardStop as stop:
                if stop.decision == Decision.ERR:
                    raise
                return None
            if kind == "other":
                continue
            if kind == "open" or len(numbers) != 1:
                return None
            peers |= numbers
            seen.append(f"图纸“{original_name(item)}”图号{next(iter(numbers))}")
        if not peers or (len(peers) == 1 and peers <= listed):
            return None
        stated = self.batch_parts()
        if stated:
            seen.append(f"同批其他提交文件写明的零件号{'、'.join(sorted(stated))}")
        return (
            f"比对源错配：特殊特性清单为多件号混装（各行件号{'、'.join(sorted(listed)) or '未读出'}），本件号未能从提交资料唯一确定；"
            + "；".join(seen)
            + "。无论本件号取哪个，都有比对来源与之不同号，按条文「不同号属比对源错配」判不通过，不逐格比较。"
        )

    def transcribe(self, image: bytes, prompt: str, schema: dict[str, Any], subject: str, *, output_correction: str | None = None) -> dict[str, Any]:
        """Every drawing tile is read twice ("…读取1", "…读取2") and keeps a mark only when both readings agree.
        The second reading must be a separate observation, not the first answer replayed from this round's cache
        (product owner, 2026-11-24)."""
        reading = re.search(r"读取([12])$", subject)
        if prompt is _DRAWING_PROMPT and reading:
            from documents.ocr.observation import ocr_observation_scope

            with ocr_observation_scope(int(reading[1])):
                return super().transcribe(image, prompt, schema, subject, output_correction=output_correction)
        return super().transcribe(image, prompt, schema, subject, output_correction=output_correction)

    def drawing_identity(self, item, typed):
        """A PDF drawing's identity from its first page's title block."""
        path = Path(str(item.file_url))
        if path.suffix.lower() != ".pdf":
            import hashlib

            metadata = getattr(item, "file_metadata", None) or {}
            digest = metadata.get("source_sha256") or metadata.get("sha256")
            if digest and hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise GuardStop(Decision.ERR, "冻结图纸内容已变化，尚未取得业务结论。")
            return "open", set(), "未读取该格式的图纸"
        page = drawing_pages(item, read_image=self.transcribe, witness=self.legacy().witness, cache=self.__dict__.setdefault("_drawing_pages_cache", {}), limit=1)[0]
        if page["kind"] == "parts_list":
            return "other", set(), "零件清单，不是零件图"
        if page["kind"] == "drawing":
            return "drawing", {layout_id(page["number"])}, "首页标题栏"
        return "open", set(), f"首页未确认零件图图号：{page['where']}"

    def batch_parts(self) -> set[str]:
        if self.group_context is None:
            return set()
        if self.group_context.unavailable_files:
            raise unable("同批存在未能读取的提交资料，不能据其余文件确定混装清单的本件号。")
        found: set[str] = set()
        for item in self.group_context.by_audit_id.values():
            if item.audit_id == self.audit_file.audit_id or (item.file_metadata or {}).get("role") == "reference":
                continue
            try:
                for number, place in labelled_parts(str(item.file_url)):
                    version = str((item.file_metadata or {}).get("file_version_id") or item.audit_id)
                    self.legacy().witness(place, number, version)
                    found.add(number)
            except Exception as exc:
                raise unable("同批提交文件的件号证据读取失败，不能据其余文件选择本件号。") from exc
        return found

    def scoped(self, ctx: RuleContext) -> tuple[str, list[tuple[str, Any, dict]], str]:
        part, how = self.own_part(ctx)
        if part is None:
            if reason := self.unreadable():
                raise unable(f"{reason}，尚不能确定本件号，需人工复核。")
            raise unable(f"{how}，尚不能按本件号过滤行范围，需人工复核。")
        rows = list_rows(self, ctx)
        if any(len(row_numbers(row, cols)) != 1 for _title, row, cols in rows if "零件" in cols):
            raise unable(f"按本件号{part}过滤时，有行的件号为空或不能唯一读取，范围尚不完整，交人工复核。")
        kept = [(title, row, columns) for title, row, columns in rows if "零件" not in columns or row_numbers(row, columns) == {part}]
        return part, kept, f"按本件号{part}过滤（本件号取自{how}），参与判定{len(kept)}行"

    @rule("物料字段、表头字段与签署闭环")
    def rule_1(self, ctx: RuleContext):
        # Header fields and signatures are checked once, whatever the rows of this part; the material fields per row
        # wait for the part filter.
        try:
            part, rows, scope = self.scoped(ctx)
            open_scope = ""
        except GuardStop as stop:
            if stop.decision != Decision.UNABLE:
                raise
            rows, scope, open_scope = [], "本件号未能确定", stop.message
        problems: list[str] = []
        # Material name and number: on every kept row ("产品名称/零件号"), or as labelled header fields.
        per_row = [(title, row) for title, row, columns in rows if "零件" in columns]
        if open_scope:
            pass
        elif per_row:
            for title, row in per_row:
                text = unicodedata.normalize("NFKC", str(row.value("零件") or ""))
                name = text
                for identifier in parts_in(text):
                    name = name.replace(identifier, "")
                if not parts_in(text) or not re.search(r"[一-鿿A-Za-z]{2,}", name):
                    self.cite(row.ws, row.row_index, row.columns["零件"].header_col)
                    problems.append(f"“{title}”第{row.row_index}行产品名称/零件号“{text.strip()}”缺物料{'编号' if not parts_in(text) else '名称'}")
                    break
        else:
            names = [value for sheet in (Sheet(ctx, ws) for ws in ctx.workbook.worksheets) for value in self.labelled(sheet, resources.PART_NAME) if compact(value)]
            numbers = [value for sheet in (Sheet(ctx, ws) for ws in ctx.workbook.worksheets) for value in self.labelled(sheet, resources.PART_NUMBER) if compact(value)]
            missing = [label for label, values in (("物料名称", names), ("物料编号", numbers)) if not values]
            if missing:
                problems.append(f"物料{'、'.join(missing)}字段不存在或内容为空")
        # Header fields: the rows above the characteristic rows, the table header included.
        sheets = Table(ctx).find_sheets("特殊特性清单", on_missing=Decision.IGNORE)
        if sheets:
            sheet = sheets[0]
            top = self.section(sheet, "特殊特性区").resolved.header_row
            _rows, columns = sheet_extent(sheet)
            texts = [_norm(cell.value()) for cell in sheet.scan_non_empty(row_min=1, row_max=top, col_min=1, col_max=columns)]
            absent = [field for field, labels in HEADER_FIELDS.items() if not any(any(_norm(label) in text for label in labels) for text in texts)]
            if absent:
                problems.append(f"表头（第1～{top}行）缺{'、'.join(absent)}字段")
        elif reason := self.unreadable():
            raise unable(f"{reason}，表头与签署尚未读取，需人工复核。")
        if problems:
            return "NG", f"{scope}。" + "；".join(problems) + "。" + ("（各行物料字段待本件号确定后核对）" if open_scope else "")
        # Signatures: an Excel original without any picture can carry neither a handwritten signature nor a stamp.
        path = str(self.audit_file.file_url)
        if not path.lower().endswith(".pdf"):
            try:
                pictures = carries_pictures(path)
            except Exception:
                pictures = True
            if not pictures:
                material_basis = "各行物料字段待本件号确定后核对" if open_scope else "物料字段与表头字段齐全"
                return "NG", f"{scope}。{material_basis}；原件没有任何图片，编制、审核、批准栏没有手写签字或电子签名图层，也没有印章，签署不闭环。"
        if open_scope:
            raise unable(f"表头字段齐全；{open_scope}")
        fields = {
            "prepared": "供应商编制栏有手写签字（或电子手写签名图层），不是打印体姓名",
            "checked": "供应商审核栏有手写签字（或电子手写签名图层），不是打印体姓名",
            "approved": "供应商批准栏有手写签字（或电子手写签名图层），不是打印体姓名",
            "stamp": "签署区至少有一处印章（受控章或公章，含电子签章图层）",
        }
        status, basis = self.visual(fields, "编制、审核、批准签字与印章")
        return status, f"{scope}；物料字段与表头字段齐全；签署：{basis}"

    def plan_marks(self, part, wanted):
        """Only evidence of the same part, characteristic and requirement can revoke the ordinary-row exemption."""
        group = self.group_context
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
            if item.audit_id == self.audit_file.audit_id or item.audit_id in typed - plans:
                continue
            path = str(item.file_url)
            metadata = item.file_metadata or {}
            version = str(metadata.get("file_version_id") or item.audit_id)
            try:
                if Path(path).suffix.lower() not in {".xlsx", ".xlsm", ".xls"}:
                    pending.update(wanted)
                    continue
                facts = NativeFacts(path, version, self.legacy().witness)
                if (digest := metadata.get("source_sha256") or metadata.get("sha256")) and facts.data["source"]["sha256"] != digest:
                    raise UnknownFact("冻结原件不一致")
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

    @rule("四类列与行内必填")
    def rule_2(self, ctx: RuleContext):
        sheets = Table(ctx).find_sheets("特殊特性清单", on_missing=Decision.IGNORE)
        if not sheets:
            if reason := self.unreadable():
                raise unable(f"{reason}，尚不能确认特殊特性清单的四类列，需人工复核。")
            return "NG", "原件中未见编号/序号、特性名称、特性及公差、特性类型四类列表头，缺列不通过。"
        part, rows, scope = self.scoped(ctx)
        for sheet in sheets:
            if rows and sheet.title not in {title for title, _row, _columns in rows}:
                continue
            columns = self.section(sheet, "特殊特性区").columns(optional=("特性编号", *_NAMES, "特性值", "特性类别"))
            missing = [
                label
                for name, label in (("特性编号", "编号/序号"), ("特性名称", "特性名称"), ("特性值", "特性及公差"), ("特性类别", "特性类型/类别"))
                if name not in columns and not (name == "特性名称" and "过程特性名称" in columns)
            ]
            if missing:
                return "NG", f"按本件号{part}过滤。特殊特性清单“{sheet.title}”缺少{'、'.join(missing)}列；按列结构判定，参与逐行必填判定0行（不表示表体无记录）。"
        if not rows:
            return "NG", f"{scope}：清单中没有本件号的特性行，应填内容缺失。"
        problems, ordinary, unresolved, exempt = [], [], [], []
        for title, row, columns in rows:
            name = next((str(row.value(column)).strip() for column in _NAMES if filled(row, column, columns)), "")
            value = str(row.value("特性值")).strip() if filled(row, "特性值", columns) else ""
            mark = str(row.value("特性类别") or "").strip() if "特性类别" in columns else ""
            where = f"“{title}”第{row.row_index}行" + (f"（{name or value}）" if name or value else "")
            blank = [label for present, label in ((filled(row, "特性编号", columns), "编号/序号"), (bool(name), "特性名称"), (bool(value), "特性及公差")) if not present]
            if _norm(mark) in _ORDINARY:
                if declared := self_declared_class(name):
                    blank.append("特性类型/类别（名称自标类别" + declared + "）")
                elif not blank:
                    exempt.append((row, columns, name, value))
            if blank:
                column = {"编号/序号": "特性编号", "特性及公差": "特性值"}.get(blank[0], "特性类别" if blank[0].startswith("特性类型") else next((c for c in _NAMES if c in columns), None))
                if column in columns:
                    self.cite(row.ws, row.row_index, columns[column].header_col)
                problems.append(f"{where}{'、'.join(blank)}为空")
        wanted = {(_independent_name(name, value), _spec_key(value)) for _row, _columns, name, value in exempt}
        marked, pending = self.plan_marks(part, wanted) if not problems else ({}, set())
        for row, columns, name, value in exempt:
            key = (_independent_name(name, value), _spec_key(value))
            if key in marked:
                for field in (*_NAMES, "特性值", "特性类别"):
                    if field in columns:
                        self.cite(row.ws, row.row_index, columns[field].header_col)
                problems.append(f"清单“{row.ws.title}”第{row.row_index}行“{name}”类别为空或“/”；{marked[key]}，不属于普通行豁免")
            elif key in pending:
                unresolved.append(f"第{row.row_index}行“{name}”")
            else:
                ordinary.append(f"第{row.row_index}行")
        if problems:
            return "NG", f"{scope}。" + "；".join(problems[:5]) + (f"等{len(problems)}行" if len(problems) > 5 else "") + "。"
        if unresolved:
            raise unable(f"{scope}；控制计划的本件号、特性与分类未能完整对应，{'、'.join(unresolved[:5])}暂不能按普通行豁免。")
        note = f"；{('、'.join(ordinary[:5]))}为仅作过程参考的普通行，特性类别留空或“/”，按已按规填写计（留痕）" if ordinary else ""
        return "PASS", f"{scope}；四类列齐全，各行编号、特性名称、特性及公差、特性类别均已填写{note}。"

    @rule("特殊特性与图纸、PGQP1三方一致")
    def rule_3(self, ctx: RuleContext):
        # A complete batch containing neither required source has no comparison to perform,
        # independent of which rows of a mixed list would have been in scope.
        group = self.group_context
        if not self.batch_files("E12") and not self.drawings():
            if not group or group.unavailable_files or any(not kind or _norm(kind) in {"unknown", "未知"} for kind in group.by_doc_type):
                raise unable("本轮资料范围或文件类型未核全，不能确认未提交图纸与PGQP1。")
            if candidate_files(self.group_context, self.audit_file.audit_id, ("图纸", "drawing", "PGQP1", "采购件质量计划"), customer="UAES").items:
                raise unable("有未归类或待核实的比对来源，不能确认未提交图纸与PGQP1。")
            ctx.record_execution()
            return "NA", "同批次未提交图纸与PGQP1，无跨表比对对象，本条不适用；未按全表统计，缺件只在包级计一次。"
        if self.own_part(ctx)[0] is None and (reason := self.unchosen_mismatch(ctx)):
            ctx.record_execution()
            return "NG", reason
        part, rows, scope = self.scoped(ctx)
        failures: list[Any]
        pending, notes, failures, sources = [], [], [], []
        same_plans, same_drawings, mismatched, possible_draw = 0, 0, [], False
        plans = self.batch_files("E12")
        for plan in plans:
            if str(plan.file_url).lower().endswith(".pdf"):
                import fitz

                with fitz.open(str(plan.file_url)) as doc:
                    if any(page_scanned(page) for page in doc):
                        pending.append(f"PGQP1“{original_name(plan)}”含扫描页，未证明全表已阅")
            with self.reading(ctx, plan, self._pgqp1):
                sheets = Table(ctx).find_sheets("PGQP1", on_missing=Decision.IGNORE)
                if not sheets:
                    pending.append(f"已提交PGQP1“{original_name(plan)}”，未定位PGQP1页签")
                for sheet in sheets:
                    numbers = set().union(*(source_numbers(v) for v in self.labelled(sheet, ("Part No/零件号",))))
                    label = f"PGQP1“{original_name(plan)}”"
                    if len(numbers) != 1:
                        pending.append(f"{label}本件号未核实（读到{'、'.join(sorted(numbers)) or '空'}）")
                    elif part not in numbers:
                        mismatched.append(f"{label}表头件号{next(iter(numbers))}")
                    else:
                        same_plans += 1
                        try:
                            data, gaps = self.pgqp_rows(ctx, sheet, plan)
                        except GuardStop as stop:
                            if stop.decision == Decision.ERR:
                                raise
                            data, gaps = [], [f"{label}特性区未定位：{stop.message}"]
                        sources.append(("PGQP1", data))
                        pending.extend(gaps)
        for source, typed in self.drawings():
            label = f"“{original_name(source)}”"
            try:
                kind, numbers, basis = self.drawing_identity(source, typed)
            except GuardStop as stop:
                if stop.decision == Decision.ERR:
                    raise
                kind, numbers, basis = "open", set(), stop.message
            if kind == "other":
                continue
            possible_draw = True
            if kind == "open" or len(numbers) != 1:
                pending.append(f"{label}的图纸身份或本件图号未核实（{basis}），不作已缺件/已错配")
            elif part not in numbers:
                mismatched.append(f"图纸{label}{basis}图号{next(iter(numbers))}")
            else:
                same_drawings += 1
                data, gaps = self.drawing_marks(source)
                sources.append(("图纸", data))
                pending.extend(gaps)
        if not plans and not possible_draw:
            return "NA", f"{scope}。同批次未提交图纸与PGQP1，本条不适用，不记作通过，缺件只在包级计一次。"
        if mismatched:
            pending.append(f"比对源错配：{'；'.join(mismatched)}，与本件号{part}不同，不逐格比较异号源；错号来源对整条结论的影响待澄清")
        if not plans:
            notes.append("同批次未提交PGQP1，以已确认同号的图纸为唯一基准")
        if plans and not possible_draw:
            pending.append("提交PGQP1但未提交图纸；这一组合的整条结论待澄清")
        list_gap = self.unreadable()
        if not list_gap and not rows:
            sheets = Table(ctx).find_sheets("特殊特性清单", on_missing=Decision.IGNORE)
            if not sheets or not all(self.section(sheet, "特殊特性区").columns(optional=("特性名称", "过程特性名称", "特性值", "特性类别")) for sheet in sheets):
                list_gap = "未定位清单特性行范围"
        if list_gap:
            pending.append(list_gap)
        items, cells = [], []
        for title, row, columns in rows:
            names = [c for c in _NAMES if filled(row, c, columns)]
            name = str(row.value(names[0])).strip() if names else ""
            spec = str(row.value("特性值") or "").strip() if "特性值" in columns else ""
            mark = str(row.value("特性类别") or "").strip() if "特性类别" in columns else ""
            region = ""
            if columns:
                # A region named by the list itself; N/A is not a tie breaker.
                for cell in row.ws[row.section.header_row]:
                    if _norm(cell.value) in {"图纸区域", "drawingzone", "工序位置", "processposition"}:
                        value = str(row.ws.cell(row.row_index, cell.column).value or "").strip()
                        if _norm(value) not in {"", "/", "n/a", "na", "-"}:
                            region = value
                        break
            places = [(row.ws, row.row_index, columns[c].header_col) for c in (*names[:1], "特性值", "特性类别") if c in columns]
            coords = [ws.cell(r, c).coordinate for ws, r, c in places]
            cells.append(places)
            items.append(Feature(f"“{title}”!{'/'.join(coords)}", name, spec, mark, region))
        active = {i for i, f in enumerate(items) if _norm(f.mark) not in _ORDINARY}
        # If extraction was incomplete, no absence claim in the reverse direction. A positive independent
        # mismatch or a completely reviewed, unpairable source item is still reportable.
        covered = set()
        by_kind: dict[Any, Any] = {}
        for kind, data in sources:
            this_source = set()
            for j, feature in enumerate(data):
                matches = pair(feature, items)
                if not matches:
                    message = described(feature) + "：清单未找到名称＋完整规格公差对应行"
                    if not feature.name or not feature.spec:
                        message = described(feature) + "：已读标记缺独立名称或规格公差，不能配对，按缺项"
                    (pending if list_gap else failures).append(message)
                    continue
                i = matches[0]
                if len(matches) != 1 or pair(items[i], data) != [j]:
                    pending.append(described(feature) + "：两键仍多解，图纸区域/工序位置未能唯一定位，不以类别选择对应行")
                    continue
                this_source.add(i)
                f = items[i]
                for place in cells[i]:
                    self.cite(*place)
                if len(notes) < 3:
                    notes.append(f"{feature.where}（{feature.position or '未列区域'}）↔清单{f.where}：{f.name} / {f.spec}")
                if mark_class(feature.mark) != mark_class(f.mark):
                    failures.append(f"{described(feature)} 与清单{described(f)}按完整公差＋特性名配对，类别符号不同")
                elif _norm(feature.mark) != _norm(f.mark):
                    notes.append(f"{feature.where}与{f.where}符号写法“{feature.mark}”/“{f.mark}”同级")
            covered.update(this_source)
            by_kind.setdefault(kind, set()).update(this_source)
        for i in sorted(active - covered):
            message = f"清单{described(items[i])}：同号对端未找到两键配对"
            if not sources or pending:
                pending.append(message + "，对端尚未核全，未认定原件缺项")
            else:
                failures.append(message + "，按缺项不通过")
        if same_drawings and same_plans and any(len(values & active) < len(covered & active) for values in by_kind.values()):
            pending.append("同号图纸与PGQP1均已提交，清单有项目仅在一方对上；此组合的整条结论待澄清")
        summary = f"{scope}。按完整公差＋独立特性名双向配对，多解再核区域/工序位置；同号图纸{same_drawings}份、PGQP1 {same_plans}份。"
        if mismatched:
            summary += "比对源错配：" + "；".join(mismatched) + "，不逐格比较。"
        if notes:
            summary += "；".join(notes[:3]) + "。"
        if failures and same_plans and not possible_draw:
            pending[:0] = ["仅在PGQP1比对中见到：" + problem for problem in failures[:2]]
            failures.clear()
        if failures:
            return "NG", summary + "；".join(failures[:5]) + "。" + (f"另有{len(pending)}处未核定，不作为缺陷。" if pending else "")
        if pending:
            raise unable(summary + "；".join(pending[:5]) + "，需人工复核。")
        return "PASS", summary + f"清单{len(active)}项与已读对端双向覆盖，类别符号一致。"
