"""Located observations from control-plan forms and their related originals."""

from __future__ import annotations

import posixpath
import re
import unicodedata
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, NamedTuple
from xml.etree import ElementTree

from documents.files.printed import printed_text
from documents.original import Original
from documents.table.reader import EvidenceBudget, TableReader

from audit.checker_lib.uaes.control_plan_rules import CHARACTERISTIC_FIELDS
from audit.checker_lib.uaes.diagnostic_sites import cell_site, checked_text_range, examined_range, sites
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.identity import DRAWING_NUMBER_LABELS, drawing_parts, header_label, labelled_number, other_project, parts_in
from audit.checker_lib.uaes.materials import DRAWING_TITLE, drawing_identity, drawing_pages
from audit.checker_lib.uaes.resources import combine, drawing_for_materials, flowchart_counterpart, pfmea_counterpart, pgqp1, pgqp1_counterpart, special_list
from audit.checker_lib.uaes.resources import control_plan as resources
from audit.checker_lib.uaes.table_read import TableRead
from audit.checker_lib.uaes.tables import TableFacts, open_tables, required_section, sheet_extent
from audit.checker_lib.uaes.visual import dimension_text, read_dimension, shown_number, transcribe_field
from audit.contracts import AuditInput, EvidenceSource, GroupContextInput
from audit.engine.rule_engine import Cell, ReadAbort, Row, RuleContext, Section, Sheet, Table
from audit.engine.rule_engine.context import ResolvedColumn, ResolvedSection, unable
from audit.engine.rule_engine.resolver import normalize_label_text
from audit.models import ModelObservation, PdfCell, PdfPage
from audit.proofs import RelationCriterion, UnreadGap, ValueComparison
from audit.tools.audit_ir import Read
from audit.tools.batch import candidate_files, original_name, related_files, version_of
from audit.tools.compare import compact, part_number_in_excerpt, same_unique
from audit.tools.part_consensus import has_batch_part_consensus
from audit.tools.read import evidence_source
from audit.tools.row_fields import header_rows
from audit.tools.scan_transcription import TRANSCRIBED, UNREADABLE, TranscribedPage
from audit.tools.text import TextReadError, read_facts
from audit.tools.visual import VisualReading, read_visual_fields

_PFD, _PFMEA, _PGQP1 = "过程流程图", "潜在过程失效模式及后果分析", "E12"

COUNTERPARTS = {
    _PFD: ("过程流程图", flowchart_counterpart),
    _PFMEA: ("PFMEA", pfmea_counterpart),
    _PGQP1: ("采购件质量计划（PGQP1）", pgqp1),
}
PART_IDENTITY = {label: RelationCriterion(left_role="控制计划", right_role=label, target_side="left", comparison=ValueComparison.TEXT, merge_scope="batch") for label, _ in COUNTERPARTS.values()}


_PLACEHOLDERS = {"", "/", "-", "--", "—", "n/a", "na", "无", "none", "tbd", "待定"}
TYPE_TEST = ("型式试验", "typetest")
FULL_DIMENSION = re.compile(r"全尺寸|fulldimension(?:al)?")


_MARKS = "■☑✓√✔□☐"


_UNCHECKED = "□☐"


_COLUMNS = ("CP工序号", "CP特性编号", "CP产品特性", "CP过程特性", "CP特殊特性", "CP规格公差", "评价测量技术", "CP频率", "CP控制方法", "CP设备工装")


# U08:6 (customer ruling 2026-11-13): a race-track dimension is a dimension registered in the plan, not the word 跑道.
# Its row fills the characteristic, special characteristic and specification columns, names a dimension-like
# characteristic, and belongs to a manufacturing operation; capability control is SPC, a control chart, Cpk or Ppk
# in the evaluation, frequency or control method column. The word lists are our reading, not the customer's.
# A dimension characteristic (U08:6 race tracks, U08:10 PGQP1 dimensions) names a size, a geometric tolerance or a
# radius ("4XR38±0.5"); roughness, leakage, hardness, cleanliness and material are measured but are not dimensions.
_DIMENSION: tuple[str, ...] = ("尺寸", "直径", "孔径", "外径", "内径", "半径", "φ", "ø", "长度", "宽度", "厚度", "高度", "深度", "距离", "间距", "角度", "倒角")


_DIMENSION += ("位置度", "同轴度", "圆度", "圆柱度", "平面度", "平行度", "垂直度", "跳动", "轮廓度", "⊥", "⊕", "◎", "○", "//")


_RADIUS = re.compile(r"(?<![a-wyz])r(?:角|\d)")


_NOT_DIMENSION = ("粗糙度", "泄漏", "测漏", "硬度", "清洁度", "材料", "成分")


# Operations that re-check a dimension rather than make it (inspections, tests, audits) or only hold and move parts.
_RECHECK = ("检验", "检查", "检测", "测试", "试验", "审核", "认可", "gp12", "iqc", "oqc", "inspection", "audit")


_NOT_MAKING = ("入库", "出库", "仓", "储存", "存储", "包装", "出货", "发货", "出荷", "交付", "storage", "stock", "packag", "delivery", "shipping")


def _manufacturing(operation: str) -> bool:
    """Whether an operation makes or changes the part; an empty name says nothing."""
    text = compact(operation)
    if not text or any(word in text for word in _NOT_MAKING):
        return False
    return not any(word in text for word in (*_RECHECK, "巡检"))


def _dimension(text: str) -> bool:
    """Whether a characteristic (its name and specification) is a dimension."""
    folded = compact(text)
    if any(word in folded for word in _NOT_DIMENSION):
        return False
    return any(word in folded for word in _DIMENSION) or _RADIUS.search(folded) is not None


_NON_PROCESS_INSPECTION = (
    *_NOT_MAKING,
    "进料",
    "来料",
    "进货",
    "入厂",
    "接收",
    "终检",
    "最终",
    "完检",
    "成品检",
    "gp12",
    "iqc",
    "oqc",
    "fqc",
    "incoming",
    "receiving",
    "outgoing",
    "final",
    "审核",
    "认可",
    "试验",
    "实验",
    "audit",
    "typetest",
)

_IN_PROCESS_INSPECTION = (
    "过程检验",
    "过程检查",
    "过程检测",
    "工序检验",
    "工序检查",
    "制程检验",
    "制程检查",
    "在线检验",
    "在线检测",
    "inprocessinspection",
    "processinspection",
)

_NON_DIMENSION_SPEC_WORDS = (
    *_NOT_DIMENSION,
    "毛刺",
    "温度",
    "湿度",
    "压力",
    "气压",
    "水压",
    "油压",
    "压强",
    "扭矩",
    "扭力",
    "力矩",
    "推力",
    "推出力",
    "拉力",
    "拔出力",
    "压入力",
    "插入力",
    "保持力",
    "剥离力",
    "电压",
    "电流",
    "电阻",
    "绝缘",
    "耐压",
    "功率",
    "转速",
    "速度",
    "时间",
    "时长",
    "周期",
    "频次",
    "重量",
    "质量",
    "密度",
    "浓度",
    "流量",
    "容量",
    "寿命",
    "盐雾",
    "膜厚",
)

_NON_DIMENSION_UNITS = re.compile(
    r"℃|°\s*[cf]\b|(?<![a-z])(?:mpa|kpa|bar|psi|kn|kg|mg|ml|rpm|kv|mv|ma|khz|hz|sec|hrc|hrb|hv|hb)(?![a-z])"
    r"|n\s*[·.・*]\s*m\b|(?<![a-z])n\.?m(?![a-z])|l/min|r/min|m/s|mm/s|[km]?ω|(?<![a-z])(?:ra|rz)\s*\d|%"
    r"|\d\s*(?:n|v)\b",
    re.I,
)

_EXPLICIT_DIMENSION_TOLERANCE = re.compile(
    r"±|\+/-"
    r"|(?:[+-]\s*\d+(?:\.\d+)?|(?:^|[^\d.])0)\s*/\s*[+-]\s*\d+(?:\.\d+)?"
    r"|\+\s*\d+(?:\.\d+)?\s*/\s*0(?![\d.])"
    r"|\d+(?:\.\d+)?\s*mm(?![a-z])"
    r"|\d+(?:\.\d+)?\s*°\s*(?:±|[+-])",
    re.I,
)


def _racetrack_operation(operation: str, previous: str = "") -> bool:
    """Whether an operation is a manufacturing step or its immediately following in-process inspection."""
    if _manufacturing(operation):
        return True
    text = compact(operation)
    if not text or any(word in text for word in _NON_PROCESS_INSPECTION):
        return False
    if any(word in text for word in _IN_PROCESS_INSPECTION):
        prev = compact(previous)
        return bool(prev) and not any(word in prev for word in _NON_PROCESS_INSPECTION) and _manufacturing(previous)
    return False


def _unnamed_dimension_spec(text: str) -> bool:
    """Whether a specification cell with a blank characteristic name explicitly states a quantitative dimension or geometric tolerance."""
    primary = re.split(r"\n\s*(?:内控|内部控制|internal control)", str(text or ""), maxsplit=1, flags=re.I)[0]
    primary = re.sub(r"^\s*(?:【\s*\d+\s*】|\[\s*\d+\s*\]|\d+(?:-\d+)?#)", "", unicodedata.normalize("NFKC", primary)).strip()
    if not primary or not _spec_like(primary):
        return False
    folded = compact(primary)
    if any(word in folded for word in _NON_DIMENSION_SPEC_WORDS) or _NON_DIMENSION_UNITS.search(primary):
        return False
    return _dimension(primary) or _EXPLICIT_DIMENSION_TOLERANCE.search(primary) is not None


def _plan_stage(value: str) -> str | None:
    """Prototype and pre-launch first: 试生产 also contains 生产."""
    text = compact(value)
    if any(term in text for term in ("样件", "试生产", "prototype", "protype", "prelaunch", "pre-launch", "pre-production")):
        return "pre-production"
    if any(term in text for term in ("量产", "生产", "sop", "production")):
        return "production"
    return None


def _has_cjk(text: str) -> bool:
    return any("一" <= char <= "鿿" for char in text)


def _key(text: Any) -> str:
    """Comparable form of a step or characteristic: its Chinese words when it has any, else all of it."""
    folded = compact(text)
    chinese = "".join(char for char in folded if _has_cjk(char))
    return chinese or folded


def _parts(value: str) -> set[str]:
    """Keep multiple numbers separate. Only a recognized layout can join spaced groups."""
    parts: set[str] = set()
    for token in re.split(r"[,，、;；\n]", value):
        if _fold(token) not in _PLACEHOLDERS:
            parts.update(labelled_number(token) or token.split())
    return parts


def _form_note(row: Row, cells: dict[int, str]) -> bool:
    """A signature block or symbol key does not describe a characteristic."""
    labels = set(cells.values())
    op = row.columns["工序名称"].header_col
    signatures = all(labels & group for group in ({"编制", "prepared", "prepared编制"}, {"审核", "checked", "checked审核"}, {"批准", "approved", "approved批准"}))
    legend = (
        cells.get(op) in {"备注", "remarks", "图例", "legend"}
        and any(value.endswith(("特性符号", "符号说明", "图例", "legend")) for col, value in cells.items() if col != op)
        and not any(row.value(k) for k in ("CP工序号", "CP特性编号", "CP规格公差", "CP控制方法") if k in row.columns)
    )
    return (signatures or legend) and not ("CP频率" in row.columns and row.value("CP频率"))


@dataclass(frozen=True)
class PlanHeading:
    """A header and only the records before the next header on the same sheet."""

    sheet: Sheet
    top: int
    start: int
    stop: int
    anchors: dict[str, int]
    cells: dict[int, dict[int, str]]

    def project(self, role: str, col: int) -> Iterator[PlanRow]:
        """Bind a single field without requiring every unrelated column to be unique."""
        sheet = self.sheet
        section = Section(sheet.ctx, ResolvedSection(sheet.ws, "控制计划区", self.top))
        positions = {**self.anchors, role: col}
        columns = {name: ResolvedColumn(name, index, self.start) for name, index in positions.items()}
        heading = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, self.start - 1, col)
        for row in section.rows_from(columns, row_anchors=tuple(columns), allow_unresolved_anchors=True):
            r = row.row_index
            if r >= self.stop:
                break
            cells = self.cells.get(r, {})
            if r < self.start or _form_note(row, cells):
                continue
            span = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, r, col)
            if span and (span.min_row < self.start or (r == self.stop - 1 and span.min_col == 1 and span.max_col == sheet_extent(sheet)[1])):
                continue
            observed = row.observation(role)
            value = "" if observed.value is None else str(observed.value).strip()
            crosses = span and span.min_col != span.max_col and not (heading and heading.min_col <= span.min_col <= span.max_col <= heading.max_col)
            if observed.state == "unresolved" or crosses or cells.get(self.anchors["工序名称"]) in {"备注", "remarks", "图例", "legend"}:
                value = UNREADABLE
            yield PlanRow(r, f"“{sheet.title}”第{r}行", "", {role: value}, sheet, positions)


@dataclass
class PlanRow:
    row: int
    where: str
    operation: str
    cells: dict[str, str] = field(default_factory=dict)
    sheet: Any = None
    columns: dict[str, int] = field(default_factory=dict)
    # The two operations a row lies between when the original draws no line separating them.
    candidates: tuple[str, ...] = ()
    # The operation number cell that owns the row ("10", or "1.物料检验" when it also names the operation).
    step: str = ""
    # Physical rows needed to read a single label continued on the next original page.
    operation_rows: tuple[int, ...] = ()

    def text(self, *names: str) -> str:
        return " ".join(self.cells.get(name, "") for name in names)

    def owners(self) -> tuple[str, ...]:
        """The operation(s) the row belongs to, each read with its operation number."""
        return tuple(f"{self.step} {name}" for name in ((self.operation,) if self.operation else self.candidates))


def operation_owners(sheet: Sheet, column: int, rows: range, skipped: set[int], *, anchors: dict[int, tuple[int, ...]] | None = None) -> dict[int, tuple[str, ...]]:
    """The operation(s) each row belongs to, read from how the operation name column is drawn.

    Horizontal lines in the name column split it into blocks; no line is drawn inside a merged cell. A name owns
    its own cell (all rows of a merged one, wherever its text is aligned). A row of a block outside every name
    belongs to the one name above or below it, and to both when it lies between two: the drawing leaves it open.
    """
    ws, ops = sheet.ws, sheet.ctx.ops

    def span(row: int) -> tuple[int, int]:
        merged = ops.get_detailed_merge_info(ws, row, column)
        return (merged.min_row, merged.max_row) if merged else (row, row)

    def line_above(row: int) -> bool:
        if span(row)[0] != row:
            return False
        return bool(getattr(ws.cell(row, column).border.top, "style", None) or getattr(ws.cell(row - 1, column).border.bottom, "style", None))

    blocks: list[list[int]] = []
    for row in rows:
        if not blocks or line_above(row):
            blocks.append([])
        blocks[-1].append(row)
    owners: dict[int, tuple[str, ...]] = {}
    for block in blocks:
        names = []
        for row in block:
            top, bottom = span(row)
            if top == row and row not in skipped and (name := str(sheet.cell(row, column).value() or "").strip()):
                names.append((name, top, bottom))
        for row in block:
            inside = [(name, top) for name, top, bottom in names if top <= row <= bottom]
            above = [(name, top) for name, top, bottom in names if bottom < row][-1:]
            below = [(name, top) for name, top, _bottom in names if top > row][:1]
            seen: dict[str, int] = {}
            for name, anchor in inside or [*above, *below]:
                seen.setdefault(name, anchor)
            owners[row] = tuple(seen)
            if anchors is not None:
                anchors[row] = tuple(seen.values())
    return owners


def _fold(value):
    return "".join(unicodedata.normalize("NFKC", "" if value is None else str(value)).split()).casefold()


def _cjk(text):
    return "".join(char for char in text if "一" <= char <= "鿿")


# A written tolerance or specification value: digits with a sign, a limit word, a diameter or a fit.
_SPEC = re.compile(r"\d")


def _spec_like(text):
    folded = _fold(text)
    return bool(_SPEC.search(folded)) and any(token in folded for token in ("±", "+", "-", "/", "max", "min", "φ", "ø", "r", "h7", "≤", "≥", "<", ">", "°", "度", "."))


def _tolerance(text):
    """The tolerance written inside a characteristic's text ("熔化温度（650°±15°）"), or ""."""
    folded = _fold(text)
    for inner in re.findall(r"[（(]([^）)]*)[）)]", folded):
        if _spec_like(inner):
            return inner
    rest = re.sub(r"[（(][^）)]*[）)]", "", re.sub(r"^\d+(?:-\d+)?#", "", folded))
    rest = "".join(char for char in rest if not ("一" <= char <= "鿿"))
    # Class marks appended to a name ("尺寸3,5") are no tolerance.
    return rest if _spec_like(rest) and not re.fullmatch(r"[\d,，]+", rest) else ""


def _marks(text):
    """A class mark as written (U08:8 修订 6: written differently is inconsistent); only layout whitespace is folded."""
    return " ".join(str(text or "").split())


def _dimension_key(text):
    return _fold(text).replace("⌀", "φ").replace("ø", "φ").replace("+/-", "±")


def _spec_key(value):
    # A printed item number is an address, not part of the dimension.
    text = re.split(r"\n\s*(?:内控|内部控制|internal control)", str(value or ""), maxsplit=1, flags=re.I)[0]
    text = _dimension_key(re.sub(r"^\s*(?:【\s*\d+\s*】|\[\s*\d+\s*\])", "", text))
    return re.sub(r"(?<![\d.])(?:\d*\.\d+)(?![\d.])", lambda n: shown_number(Decimal(n[0])), text)


def _independent_name(value, spec=""):
    """Strip only the characteristic's serial, class suffix and its own specification, never an object or datum."""
    text = unicodedata.normalize("NFKC", str(value or "")).strip()
    numbered = bool(re.match(r"^\d+(?:-\d+)?#", text))
    text = re.sub(r"^\s*(?:\d+(?:-\d+)?#(?:-\d+)?|【\d+】|\[\d+\])\s*", "", text)
    text = _dimension_key(text)
    key = _spec_key(spec)
    if key and text.endswith("(" + key + ")"):
        text = text[: -len(key) - 2]
    elif key and text.endswith(key):
        text = text[: -len(key)]
    if numbered:
        text = re.sub(r"(?:sc/[12]|sc|cc|yc|ys|[1235](?:[,，][1235])*|★)$", "", text).strip()
    # A bare dimension (including its diameter/envelope glyphs), a class, or a frame ID supplies no name.
    if not re.search(r"[一-鿿]|[a-z]{2,}", text) or text in {"sc", "cc", "yc", "ys", "mm", "deg"}:
        return ""
    return text


_DOCUMENT_REFERENCE = re.compile(r"《[^》]*》?|<<[^>]*>>")


def _without_documents(text):
    return " ".join(_DOCUMENT_REFERENCE.sub(" ", text or "").split())


class FlowFeature(NamedTuple):
    name: str
    specification: str


def flow_features(text: str) -> tuple[FlowFeature, ...]:
    """An explicit enumeration creates one operand per name. Keep ratios, units and ranges intact."""
    value = _without_documents(text)
    numbered = re.split(r"(?:^|\s+)\d+[.、](?!\d)", value)
    if len(numbered) > 2 and not numbered[0]:
        items = numbered[1:]
    else:
        items = re.split(r"[/／]", value)
        if not all(re.match(r"\s*[一-鿿A-Za-z]*[一-鿿]{2}", item) for item in items):
            items = [value]
    return tuple(FlowFeature(item.strip(), _tolerance(item)) for item in items if item.strip())


_OOXML = {
    "main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "rel": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "pkg": "http://schemas.openxmlformats.org/package/2006/relationships",
    "xdr": "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
}


def anchored_pictures(path, title):
    """Keep the original picture bytes to pair an operation symbol with its legend, including EMF/WMF."""

    def rels(archive, part):
        name = posixpath.join(posixpath.dirname(part), "_rels", posixpath.basename(part) + ".rels")
        if name not in archive.namelist():
            return {}
        root = ElementTree.fromstring(archive.read(name))
        return {rel.get("Id"): posixpath.normpath(posixpath.join(posixpath.dirname(part), rel.get("Target"))) for rel in root.findall("pkg:Relationship", _OOXML)}

    out = []
    with zipfile.ZipFile(path) as archive:
        book = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        targets = rels(archive, "xl/workbook.xml")
        sheet = next((targets.get(item.get(f"{{{_OOXML['rel']}}}id")) for item in book.iter(f"{{{_OOXML['main']}}}sheet") if item.get("name") == title), None)
        if sheet is None:
            return out
        for drawing in rels(archive, sheet).values():
            if "/drawings/" not in drawing or not drawing.endswith(".xml"):
                continue
            media = rels(archive, drawing)
            root = ElementTree.fromstring(archive.read(drawing))
            for anchor in list(root):
                start, end = anchor.find("xdr:from", _OOXML), anchor.find("xdr:to", _OOXML)
                blip = anchor.find(".//a:blip", _OOXML)
                if start is None or blip is None:
                    continue
                target = media.get(blip.get(f"{{{_OOXML['rel']}}}embed"))
                if target is None or target not in archive.namelist():
                    continue
                first_column = int(start.findtext("xdr:col", "0", _OOXML)) + 1
                last_column = int(end.findtext("xdr:col", "0", _OOXML)) + 1 if end is not None else first_column
                out.append((int(start.findtext("xdr:row", "0", _OOXML)) + 1, first_column, last_column, archive.read(target)))
    return out


# CP:2 traceability carriers and FIFO words (批次号／炉号／序列号／流转卡等; "按批次管理" or "可追溯" alone is no carrier).


# Only storage movements, not storage and picking alone, belong to both obligations.
_STAGES = (
    ("出货", ("出货", "发货", "发运", "出荷", "交付", "delivery", "shipping", "outgoing")),
    ("出入库", ("入库", "出库", "warehousereceipt", "warehouseissue")),
    ("仓储或领用", ("仓", "库存", "储存", "存储", "存放", "领用", "领料", "发料", "storage", "stock", "warehouse")),
    ("进料", ("进料", "来料", "收货", "原材料", "原料", "物料检验", "iqc", "incoming", "receiving")),
)


_EVERY = ("全检", "100%", "每件", "每个零件", "逐件")


_COUNTS: dict[str, int | str] = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "十": 10, "十二": 12, "半": "0.5", "once": 1, "twice": 2, "two": 2}
_NUMBER = r"(?:[0-9]+(?:\.[0-9]+)?|十二|[一二两三四五六十半]|once|twice|two)"
_CALENDAR = r"(?:年(?!度)|季度?|个月|月|months?|years?|yr)"
_SAMPLE_SIZE = re.compile(r"(\d+)(件|个(?!月|批|班|小时)|pcs|pc|只|块)")
_MONTHS = re.compile(
    rf"(?P<count>{_NUMBER})次?(?:/每?|per)(?P<months>{_NUMBER})?(?P<unit>{_CALENDAR})"
    rf"|(?P<prefix>每隔?|every|each|/)(?P<length>{_NUMBER})?(?P<cycle>{_CALENDAR})(?:(?P<times>{_NUMBER})次)?"
    rf"|(?P<span>{_NUMBER})(?P<duration>{_CALENDAR})(?:/次|(?P<repeat>{_NUMBER})次)"
    rf"|(?P<fixed>年度|yearly|annually|quarterly|monthly)"
)


def _count(value: str | None) -> Decimal:
    return Decimal(_COUNTS.get(value, value) if value else 1)


def calendar_period(text: str, *, bare=False) -> Decimal | None:
    """Months per execution. Zero means the wording is contradictory or qualified; no period is None."""
    periods = set()
    for line in text.splitlines():
        value = _fold(line).replace("once/every", "every").replace("once/each", "each")
        if not value:
            continue
        matches = list(_MONTHS.finditer(value))
        if bare:
            if len(matches) != 1:
                return None
            match = matches[0]
            if match[0] != value:
                # A sample count beside an interval does not change the interval.
                before, after = value[: match.start()], value[match.end() :]
                quantity = _SAMPLE_SIZE.fullmatch(before.removesuffix("/") or after.removeprefix("/"))
                if (before and after) or not quantity or not int(quantity[1]):
                    return None
        if matches and re.search(r"不再|无需|免检|不要求|取消|停用|若|例如|示例|暂定|notrequired", value):
            return Decimal(0)
        for m in matches:
            unit = m["unit"] or m["cycle"] or m["duration"] or m["fixed"]
            size = 12 if unit.startswith(("年", "year", "yr", "annual")) else 3 if unit.startswith(("季", "quarter")) else 1
            count = _count(m["count"] or m["times"] or m["repeat"])
            length = _count(m["months"] or m["length"] or m["span"])
            periods.add(size * length / count if count else Decimal(0))
    return next(iter(periods)) if len(periods) == 1 else Decimal(0) if periods else None


_UNITS = (
    ("班", ("每班", "eachshift", "pershift")),
    ("天", ("每天", "每日", "/天", "天/次", "perday", "eachday", "daily")),
    ("周", ("每周", "/周", "perweek", "weekly")),
    ("箱", ("每箱", "eachbox", "perbox")),
)


def batch_interval(text):
    folded = _fold(text)
    if match := re.search(rf"(?:每隔?|/|每个)({_NUMBER})?个?批", folded):
        return _count(match[1])
    if re.search(r"perbatch|eachlot|perlot|eachbatch|everybatch|^批次$", folded):
        return 1
    return None


def _asserted_term(value, terms):
    """Read complete, simple affirmative/negative requirements. A mere mention in other prose is unknown."""
    term = "(?:" + "|".join(map(re.escape, sorted(terms, key=len, reverse=True))) + ")"
    subject = r"(?:(?:sc|cc|yc|ys|特殊|关键|重要|跑道)?(?:尺寸|特性))?"
    yes = rf"{subject}(?:现行|现|须|必须|应)?(?:实施|使用|采用|进行|执行|监控|绘制|记录|标注|标识)?{term}(?:图|检验|检查|控制|管控|监控|分析|管理|记录|抽样|检测)?(?:[≥>]=?\d+(?:\.\d+)?)?"
    no = rf"{subject}(?:已)?(?:停用|取消|停止|不再|无需|不用|不要求|不|无|非)(?:进行|采用|使用|实施|执行|做|作)?{term}(?:图|管控|控制|检验|检查|要求)?"
    if re.search(term, _fold(value)) and re.search(r"假设|例如|举例|若|如果|历史|曾经|培训|示例", _fold(value)):
        return None
    states = []
    for phrase in re.split(r"[,，;；、。\n]", str(value or "")):
        words = _fold(phrase)
        if not re.search(term, words):
            continue
        states.append(True if re.fullmatch(yes, words) else False if re.fullmatch(no, words) else None)
    if not states:
        return False
    return states[0] if all(s is states[0] for s in states) else None


def _sampling(text):
    """(every piece, sample size, per cavity, hours between samples, other frequency unit) written in `text`."""
    folded = _fold(text)
    every = _asserted_term(text, _EVERY)
    size = _SAMPLE_SIZE.search(folded) or re.fullmatch(r"(\d+)", folded)
    per_cavity = bool(size) and any(word in folded[size.end() : size.end() + 6] for word in ("/腔", "/cav", "每腔"))
    hours = None
    found = re.search(rf"({_NUMBER})次/({_NUMBER})?(?:h|小时)", folded)
    if found:
        count = _count(found[1])
        hours = float(_count(found[2]) / count) if count else None
    elif found := re.search(rf"(?:每隔?|/)({_NUMBER})?(?:h|小时)(?:抽?({_NUMBER})次)?", folded):
        count = _count(found[2])
        hours = float(_count(found[1]) / count) if count else None
    elif found := re.search(rf"({_NUMBER})(?:h|小时)(?:/次|一次)", folded):
        hours = float(_count(found[1]))
    unit = "批" if batch_interval(text) else next((name for name, words in _UNITS if any(word in folded for word in words)), None)
    return every, (int(size.group(1)) if size else None), per_cavity, hours or None, unit


def _resource() -> Any:
    document = resources.DOCUMENT
    columns = tuple(column.model_copy(update={"aliases": (*column.aliases, "特性类型")}) if column.canonical_name == "CP特殊特性" else column for column in document[2])
    return combine(
        (document[0], document[1], columns),
        ((), (), resources.PG_CHARACTERISTIC_COLUMNS),
        pgqp1.DOCUMENT,
        pgqp1_counterpart.DOCUMENT,
        flowchart_counterpart.DOCUMENT,
        pfmea_counterpart.DOCUMENT,
        special_list.DOCUMENT,
    )


RESOURCE = _resource()


class Reading(ModelObservation):
    complete: bool
    read_rows: list[str]


class Statement(ModelObservation):
    source: str
    quote: str


class Order(Statement):
    kind: Literal["oldest_first", "different_order", "mention", "unknown"]


class OrderReading(Reading):
    facts: list[Order]


AuditKind = Literal["type_test", "annual_material", "dimension_only_excluded", "other_annual", "other", "unknown"]


class AuditItem(Statement):
    kind: AuditKind
    name: str
    translation: str | None


class AuditReading(Reading):
    facts: list[AuditItem]


class Application(Statement):
    name: str
    kind: Literal["test_named", "test_instruction", "test_period_annual", "mention", "unknown"]


class ApplicationReading(Reading):
    facts: list[Application]


def _read_rows(task, rows, instruction, model):
    """One bounded request per reading step. Identical original rows share a reading, not a location."""
    if not rows:
        return []
    unique = list(dict.fromkeys(tuple(row.items()) for row in rows))
    indices = {row: i for i, row in enumerate(unique)}
    keys = {f"R{i}|{k}": (i, k, text) for i, row in enumerate(unique) for k, text in row}
    fields = {key: text for key, (_, _, text) in keys.items()}
    output = [[] for _ in unique]
    try:
        read = read_facts(
            task,
            sources=fields,
            instructions=instruction + "R编号代表独立的原行，禁止跨编号补义。source填完整的输入键；quote逐字抄该字段全文，含否定和例外。read_rows逐个列出已读完的R编号；完整读完所有行才标complete。",
            result=model,
        )
        if not read.complete or len(read.read_rows) != len(unique) or set(read.read_rows) != {f"R{i}" for i in range(len(unique))}:
            raise unable("未能完整读取表格范围。")
        for f in read.facts:
            if not f.quote.strip() or fields.get(f.source) != f.quote:
                raise unable("不能把读取的事实对应到指定原行的完整文字。")
            i, k, _ = keys[f.source]
            output[i].append(f.model_copy(update={"source": k}))
    except ReadAbort as exc:
        # A failed read is frozen with these rows. Continue checking independent native evidence.
        return [exc.problem if isinstance(exc, TextReadError) else None] * len(rows)
    return [output[indices[tuple(row.items())]] for row in rows]


def _row_fields(row, names=None):
    """Capture the literal cell and its actual merged anchor; never append a neighbouring row."""
    sheet = row.sheet
    if sheet is None:
        raise unable("未能定位控制计划原行。")
    if names is None:
        columns = {c.col_index for c in sheet.scan_non_empty(row_min=row.row, row_max=row.row, col_min=1, col_max=sheet.ws.max_column)}
        columns.update(row.columns.values())
    else:
        columns = {row.columns[k] for k in names if k in row.columns}
    labels = {col: name for name, col in row.columns.items()}
    fields = {}
    for col in sorted(columns):
        merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row.row, col)
        cell = sheet.ws.cell(merged.min_row, merged.min_col) if merged else sheet.ws.cell(row.row, col)
        if cell.value is not None and str(cell.value).strip():
            fields[labels.get(col, f"第{col}列")] = (str(cell.value), cell.row, cell.column)
    return fields


def _text(fields):
    return {key: value[0] for key, value in fields.items()}


_ORDER_PROMPT = (
    "读同一工序行的取用顺序，oldest_first指当前明确要求先入库批次先领/先发，含等义描述；different_order指明确不执行此顺序或要求其他顺序。"
    "历史、假设、示例、仅列名称、时限、效率、培训内容都不等于现行要求，记mention；无顺序陈述返回空数组。须连同本行其他单元格理解，不截断否定。"
)


_AUDIT_PROMPT = (
    "这是同一条产品审核项目及描述。分别摘每一项实际定义的型式试验(type_test)、年度材质检测(annual_material)、仅年度复核尺寸且明确排除型式试验和年度材质检测"
    "(dimension_only_excluded)、另有年度确认但性质未定(other_annual)、其他事项(other)、性质有歧义(unknown)。"
    "项目名称、检测手段或合格限值本身不能说明是型式试验。否定或举例不是实际定义，不用相邻行补义。"
    "有多个事项须分开列。name逐字抄本行标识该事项的完整项目名称，不用‘年度’‘试验’等上位词代替具体名称。若同一原行并列写出同一事项的另一语言名称，translation填该原文名称，否则null。quote须出自给出该性质或限定的字段。"
)


_APPLICATION_PROMPT = (
    "PG开头字段是所查项目及其原行定义，不能作为控制计划证据。name照抄PG项目名；仅引用本行控制计划字段。test_named指产品/过程/规格公差列实际命名该项；"
    "test_instruction指本行明确给出针对同一试验的分析或实施要求（方法、规格、频次、控制等）；注意同对象不同试验，不能把无关要求当成它的分析。"
    "test_period_annual指同一控制计划原行明确为该项目规定每年执行。周期可以与项目名称分列；不得引用PG原行的周期当作控制计划的周期。"
    "同一字段兼有多项事实则分别摘。被否定、假设、历史或只是例子的标mention，不得当实际项目。"
)


def _manual_only(name):
    # A partial manual step cannot exempt a compound operation. Match whole actions, not words in prose.
    action = r"(?:纯)?(?:人工|手工)?(?:目视(?:检查|检验)?|自然冷却)|(?:手工|人工)(?:去毛刺|包装|装箱|检视|检查)|visualinspection|naturalcooling"
    actions = re.split(r"[、,，/；;＋+]|以及|与|和", _fold(name))
    if all(re.fullmatch(action, part) for part in actions):
        return True
    if any(re.fullmatch(r"(?:自动|机械|机床).*|清洗", part) for part in actions):
        return False
    # An unrecognized description does not establish whether equipment is physically required.
    return None


def _date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = unicodedata.normalize("NFKC", str(value or "")).strip()
    text = re.sub(r" 00:00:00(?:\.0+)?$", "", text)
    if not (match := re.fullmatch(r"(\d{2}|\d{4})[./\-年](\d{1,2})[./\-月](\d{1,2})日?", text)):
        return None
    year, month, day = map(int, match.groups())
    try:
        return date(2000 + year if len(match[1]) == 2 else year, month, day)
    except ValueError:
        return None


_HISTORY = ("变更履历", "更改履历", "修订履历", "修改履历", "版本履历", "变更记录", "更改记录", "修订记录", "修改记录", "修改历史", "变更历史", "revisionhistory", "changerecord", "changelog")


_HISTORY_CONTENT = ("修改说明", "变更内容", "修改内容", "更改内容", "改版理由", "修订说明", "revisionreason", "revisionexplanation", "revisionexplaination")


_HISTORY_DATE = ("日期", "修改日期", "变更日期", "修订日期", "date", "revisiondate", "changedate")


_DRAWING_FIELDS = {
    "part": ("物料编号", "零件号", "产品件号", "Part No.", "Part Number"),
    "drawing_number": DRAWING_NUMBER_LABELS,
    "name": ("零件名称", "零件名", "名称", "Part Name", "Designation"),
    "project": resources.PROJECT_LABELS,
    "version": ("图纸版本", "版本号", "版本", "Version", "Rev."),
    "issue": ("图纸日期", "发布日期", "更改日期", "修订日期", "Drawing Date", "Issue Date", "Revision Date"),
    "drawn": ("制图日期", "绘图日期", "设计日期", "Date Drawn", "Drawn Date"),
    "review": ("审核日期", "审查日期", "校核日期", "Review Date", "Checked Date", "Check Date"),
    "approved": ("批准日期", "Approved Date", "Approval Date"),
}


_LABEL_KEYS = (
    frozenset(_fold(alias) for _, aliases in resources.INDEPENDENT_HEADER_FIELDS for alias in aliases)
    | frozenset(_fold(alias) for aliases in _DRAWING_FIELDS.values() for alias in aliases)
    | frozenset(_fold(alias) for alias in resources.OTHER_HEADER_LABELS)
)


class DrawingTitle(ModelObservation):
    part: str | None
    drawing_number: str | None
    name: str | None
    project: str | None
    version: str | None
    issue: str | None
    drawn: str | None
    review: str | None
    approved: str | None


_TITLE_PROMPT = (
    "只转写这份原件的标题栏字段，不判断，不从图形中的数字或其他字段推断。"
    "part=物料编号或零件号；drawing_number=图号；name=零件名称或名称/Designation；"
    "project=项目名或项目号；version=图纸版本；issue=当前图纸发行或修订日期；drawn=制图日期；review=审核或校核日期；approved=批准日期。"
    "所有值只取同一图纸当前版本；不抄历史版本，不抄首次用于、相邻图号或通用页脚。不明确或不存在的字段填null。"
)


class History(NamedTuple):
    state: str
    latest: date | None = None
    place: str = ""


def _label_cell(value):
    return any(header_label(value, (key,))[0] for key in _LABEL_KEYS)


def _boxed_placeholder(value):
    """Printed bilingual caption and separate placeholder inside one form box."""
    label, *rest = re.split(r"\n|[ \t]{2,}", str(value).strip())
    if rest and _fold(rest[-1]) in _PLACEHOLDERS and _has_cjk(label):
        return " ".join([label, *rest[:-1]]), rest[-1].strip()
    return "", ""


class DrawingFeature(NamedTuple):
    name: str
    specification: str
    cpk: str | None
    place: str
    operands: tuple[Place, ...]


# A structured drawing inventory only supplies a complete baseline when the source itself
# calls it complete. An arbitrary control plan, partial list or similar-number chart is not a drawing.
_DRAWING_TABLES = {"图纸全部特殊特性", "图纸特殊特性全表", "allmarkedcharacteristics", "drawingallspecialcharacteristics"}


_DRAWING_TABLE_COLUMNS = {
    "name": {"特性名称", "特殊特性名称", "特性", "characteristicname"},
    "specification": {"图纸规格", "规格", "规格/公差", "尺寸/要求", "尺寸规格", "specification"},
    "cpk": {"cpk检验要求", "cpk要求", "cpk控制要求", "cpkrequirement"},
}


_CP_RESOURCE = RESOURCE


_CP_FREQUENCY = _CP_RESOURCE.columns["CP频率"]


PLAN_LAYOUT = replace(_CP_RESOURCE, columns={**_CP_RESOURCE.columns, "CP频率": _CP_FREQUENCY.model_copy(update={"aliases": (*_CP_FREQUENCY.aliases, "频次")})})
FORMATS = frozenset({".docx", ".pdf", ".xls", ".xlsm", ".xlsx"})


@contextmanager
def read_plan(doc: Original, batch: GroupContextInput, *, rows_only: bool = False) -> Iterator[PlanFacts]:
    with open_tables(doc, PLAN_LAYOUT, resources.PDF_SPECS, ("控制计划",), rows_only=rows_only) as tables:
        read = PlanFacts(doc, batch, tables)
        try:
            yield read
        finally:
            read.close()


class PartPair(NamedTuple):
    point_id: str
    document: str
    left: Read[str]
    right: Read[str]


class PlanTableSearch(NamedTuple):
    point_id: str
    quote: str
    total: int
    regions: tuple[EvidenceSource, ...]


def _scanned_plan_headings(page: TranscribedPage, op_col: int, labels: frozenset[str]) -> tuple[str, ...]:
    """A missing column requires every physical leaf heading, including those outside the selected roles."""
    if len(page.pair.grids) != 1:
        return ()
    (grid,) = page.pair.grids
    ((_, first, rows),) = page.visible.tables
    cells = (first, *rows)
    names = {_key(label) for label in PLAN_LAYOUT.columns["工序名称"].aliases}
    anchors = [(top, bottom) for top, left, bottom, right in grid.spans if left + 1 == right == op_col and _key(cells[top][left]) in names]
    if len(anchors) != 1:
        return ()
    ((start, end),) = anchors
    leaves = {}
    for top, left, bottom, right in grid.spans:
        if not start <= top < end:
            continue
        text = cells[top][left]
        if any(_key(row[left]).rstrip(".") in labels for row in page.row_pair(top + 1)):
            return ()
        if bottom == end and right == left + 1 and text.strip() and text != UNREADABLE:
            leaves[left] = text
    if len(leaves) != len(grid.xs) - 1:
        return ()
    return tuple(leaves[col] for col in range(len(leaves)))


class PlanFacts(TableRead):
    """The original's rows, labels, graphics and source-addressed counterparts."""

    def __init__(self, doc: Original, batch: GroupContextInput, facts: TableFacts) -> None:
        super().__init__(doc, batch, facts)
        self.part_places: list[Place] = []
        self._pdf_dimensions: dict[tuple[str, int, tuple], tuple[PdfPage, tuple[str, str, str, str | None] | None]] = {}
        self._pdf_pictures: dict[tuple[str, int], list] = {}
        self.peers: list[PartPair | PlanTableSearch | UnreadGap] = []

    section = staticmethod(required_section)
    transcribe = staticmethod(transcribe_field)

    def window(self, sheet, first: int, left: int, last: int, right: int) -> tuple[EvidenceSource, ...]:
        """An inspected native rectangle, not a fabricated PDF cell or an instruction to edit its corner."""
        if first == last and left == right and min(first, left) > 0:
            return sites(cell_site(self, sheet, first, left))
        return sites(examined_range(self, sheet, first, left, last, right))

    def missing_resource_heading(self, sheet, top: int, bottom: int, width: int, first_operation: int, op_col: int, labels: frozenset[str]) -> tuple[EvidenceSource, ...]:
        if self.doc.path.suffix.lower() != ".pdf":
            return self.window(sheet, top, 1, bottom, width)
        version = self.doc.file_version_id
        page = self.facts.page_of(sheet.ws, first_operation, op_col)
        if page and (scan := self.facts.transcribed_page(version, page)):
            headings = _scanned_plan_headings(scan, op_col, labels)
            if not headings:
                return ()
            source = evidence_source(version, PdfPage(page=page), TRANSCRIBED + " | ".join(headings), visual=True)
            self.facts.reads.include((source,))
            return (source,)
        # The converted grid identifies the band. Only the original table can prove it has no such column.
        start = self.window(sheet, top, 1, top, 1)
        end = self.window(sheet, first_operation, op_col, first_operation, op_col)
        if not start or not end:
            return ()
        first, operation = start[0].locator, end[0].locator
        if not isinstance(first, PdfCell) or not isinstance(operation, PdfCell) or first.page != operation.page or first.row >= operation.row:
            return ()
        tables = [t for t in self.doc.snapshot.get("tables", ()) if t.get("page") == first.page]
        if len(tables) != 1:
            return ()
        table = tables[0]
        reader = TableReader(table, EvidenceBudget())
        boxes = []
        for row in range(first.row, operation.row):
            for col in range(1, table["cols"] + 1):
                cell = reader.cell(row, col)
                box = (cell.get("source") or {}).get("bbox")
                if cell["state"] != "known" or not box or _key(cell["value"]).rstrip(".") in labels:
                    return ()
                boxes.append(box)
        left, upper, right, lower = zip(*boxes, strict=True)
        region = PdfPage(page=first.page, region=(min(left), min(upper), max(right), max(lower)))
        return (EvidenceSource(file_version_id=self.doc.file_version_id, kind="structure", locator=region),)

    def windows(self, rows: list[PlanRow], *roles: str, require_readable: bool = False) -> tuple[EvidenceSource, ...]:
        """Bound only consecutive searched records. Exclude intervening rows belonging to another operation."""
        groups: dict[tuple, list[int]] = {}
        for row in rows:
            cols = [row.columns[role] for role in roles if role in row.columns]
            if row.sheet is None:
                continue
            # Intervening unrelated cells are not part of a negative search.
            for col in sorted(set(cols)):
                groups.setdefault((row.sheet, col), []).append(row.row)

        if self.doc.path.suffix.lower() == ".pdf":
            # A converted column can cross pages. Only known cells in the original grid prove a text search.
            cells = []
            for (sheet, col), indexes in groups.items():
                for r in indexes:
                    source = cell_site(self, sheet, r, col)
                    if source is None or (require_readable and not isinstance(source.locator, PdfCell)):
                        return ()
                    cells.append(source)
            return tuple(dict.fromkeys(cells))

        feature_search = roles in (CHARACTERISTIC_FIELDS, (*CHARACTERISTIC_FIELDS, "工序名称"))

        def window(sheet, start, end, col):
            if require_readable:
                return sites(checked_text_range(self, sheet, start, col, end, col, purpose="feature_search" if feature_search else "text"))
            return self.window(sheet, start, col, end, col)

        areas = []
        for (sheet, col), indexes in groups.items():
            ordered = sorted(set(indexes))
            start = previous = ordered[0]
            for index in ordered[1:]:
                if index != previous + 1:
                    areas.append(window(sheet, start, previous, col))
                    start = index
                previous = index
            areas.append(window(sheet, start, previous, col))
        return tuple(src for area in areas for src in area) if all(areas) else ()

    def anchor(self, where: str) -> tuple[EvidenceSource, ...]:
        """Return the original position, or leave the operand unlocated."""
        if not isinstance(where, Place):
            return ()
        if where.source:
            self.facts.reads.include((where.source,))
            return (where.source,)
        if where.cell:
            return sites(cell_site(self, *where.cell))
        return ()

    def plan_sheets(self, ctx: RuleContext) -> list[Sheet]:
        sheets = Table(ctx).find_sheets("控制计划") if ctx.workbook is not None else []
        if not sheets:
            if unread := self.unread_pages():
                raise unable(f"原件第{'、'.join(map(str, unread))}页的扫描内容未能读清，检查程序未能读取控制计划表格，需人工复核。")
            if self.doc.path.suffix.lower() == ".pdf" and self.scope.workbook is None:
                raise unable("PDF原件未能转换出控制计划表格，检查程序未能读取，需人工复核。")
            raise unable("未能在原件中找到控制计划工作表（工序名称/操作描述与评价/测量技术表头），检查程序未能读取，需人工复核。")
        return sheets

    @staticmethod
    def plan_columns(sheet: Sheet, section: Section) -> dict[str, ResolvedColumn]:
        columns = section.columns("工序名称", optional=_COLUMNS)
        heading = section.resolved.header_row
        op = columns["工序名称"].header_col
        merge = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, heading, op)
        first = merge.min_row if merge else heading
        start = max(col.data_start_row for col in columns.values())
        heads = {(cell.row_index, cell.col_index): _fold(cell.value()) for cell in sheet.scan_non_empty(row_min=first, row_max=start - 1, col_min=1, col_max=sheet_extent(sheet)[1])}
        aliases = {_fold(label): role for role in _COLUMNS for label in sheet.ctx.resource.columns[role].aliases}
        for (row, col), text in heads.items():
            role = resources.CHARACTERISTIC_HEADINGS.get(text)
            # A horizontal ruling can split a single heading. Join only adjacent
            # cells in that column, inside the heading band, to form a full alias.
            if below := heads.get((row + 1, col)):
                joined = aliases.get(text + below) or aliases.get(text + "/" + below)
                if joined:
                    role = joined
            if role:
                if role in columns and columns[role].header_col != col:
                    raise unable(f"“{sheet.title}”有多列同名表头，需按原件核实。")
                columns[role] = ResolvedColumn(role, col, start)
        # The two "No." headings are distinguished by their immediate neighbours.
        for role, neighbour in (("CP工序号", "工序名称"), ("CP特性编号", "CP产品特性")):
            if role in columns or neighbour not in columns:
                continue
            col = columns[neighbour].header_col - 1
            if col > 0 and any(_fold(sheet.cell(row, col).value()) in {"no.", "no"} for row in range(first, columns[neighbour].data_start_row)):
                columns[role] = ResolvedColumn(role, col, columns[neighbour].data_start_row)
        return columns

    @staticmethod
    def plan_headings(sheet: Sheet) -> Iterator[PlanHeading]:
        """Locate each table from its anchors, including merged or bilingual header rows."""
        spec = sheet.ctx.resource.sections["控制计划区"]
        aliases = {name: tuple(map(normalize_label_text, sheet.ctx.resource.columns[name].aliases)) for name in spec.header_anchors}
        height, width = sheet_extent(sheet)
        cells: dict[int, dict[int, str]] = {}
        for r, c in sheet.ctx.ops.iter_filled_cell_positions(sheet.ws, row_min=1, row_max=height, col_min=1, col_max=width):
            cells.setdefault(r, {})[c] = compact(sheet.ws.cell(r, c).value)
        for span in sheet.ws.merged_cells.ranges:
            if value := cells.get(span.min_row, {}).get(span.min_col):
                for row in range(span.min_row + 1, min(height, span.max_row) + 1):
                    cells.setdefault(row, {})[span.min_col] = value
        bands: list[tuple[int, int, dict[str, int]]] = []
        grid = {(r, c): text for r, labels in cells.items() for c, text in labels.items()}
        for row, anchors in header_rows(grid, aliases, require=spec.header_anchors, normalize=normalize_label_text):
            spans = [span for col in anchors.values() if (span := sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, col))]
            first = min([row, *(s.min_row for s in spans)])
            last = max([row, *(s.max_row for s in spans)])
            if bands and first <= bands[-1][1] + 1 and anchors == bands[-1][2]:
                first = bands.pop()[0]
            bands.append((first, last, anchors))
        for index, (top, last, anchors) in enumerate(bands):
            stop = bands[index + 1][0] if index + 1 < len(bands) else height + 1
            yield PlanHeading(sheet, top, last + 1, stop, anchors, cells)

    def plan(self, ctx: RuleContext) -> list[PlanRow]:
        """Every characteristic row of the control plan; repeated page headers of a PDF are not rows."""
        rows: list[PlanRow] = []
        for sheet in self.plan_sheets(ctx):
            section = self.section(sheet, "控制计划区")
            columns = self.plan_columns(sheet, section)
            controls = {columns[k].header_col for k in ("工序名称", "CP规格公差") if k in columns}
            for role in ("CP产品特性", "CP过程特性"):
                if role in columns and columns[role].header_col in controls:
                    raise unable(f"“{sheet.title}”的特性栏与工序或规格栏未能区分，需按原件核实。")
            start = max(column.data_start_row for column in columns.values())
            last_row, width = sheet_extent(sheet)
            header = [self._cells(sheet, row, width) for row in range(1, start)]
            kept, repeated = [], set()
            seam = {}
            op = columns["工序名称"].header_col
            number = columns["CP工序号"].header_col if "CP工序号" in columns else None
            printed = self.doc.path.suffix.lower() == ".pdf" and number is not None
            titles = {col: compact(sheet.cell(section.resolved.header_row, col).value()) for col in (op, number) if col is not None}
            for row in section.rows_from(columns):
                # A page footer spanning all columns has no separate operation or characteristic.
                # A partial merge still has its own fields and must remain in the plan.
                if row.row_index == last_row:
                    footer = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, last_row, 1)
                    if footer and footer.min_row == footer.max_row and footer.max_col == width:
                        continue
                cells = self._cells(sheet, row.row_index, width)
                if _form_note(row, dict(cells)):
                    repeated.add(row.row_index)
                    continue
                # A PDF page repeats the title block and column headings: each such row is one of the first page's.
                if cells and any(cells <= block for block in header if block):
                    repeated.add(row.row_index)
                elif printed and all(title and dict(cells).get(col, "").startswith(title) for col, title in titles.items()):
                    # A page break can put the following step number and a repeated name fragment
                    # in the bottoms of the heading cells. They are not another operation.
                    repeated.add(row.row_index)
                    if number is not None:
                        seam[row.row_index] = (dict(cells)[number].removeprefix(titles[number]), dict(cells)[op].removeprefix(titles[op]))
                else:
                    kept.append(row)
            if not kept:
                continue
            span = range(kept[0].row_index, kept[-1].row_index + 1)
            owners = operation_owners(sheet, op, span, repeated)
            steps = operation_owners(sheet, number, span, repeated) if number is not None else {}
            first = len(rows)
            for row in kept:
                names = owners.get(row.row_index, ())
                values = {name: str(row.value(name) or "").strip() for name in columns if name != "工序名称"}
                where = f"“{sheet.title}”第{row.row_index}行"
                operation, between = (names[0], ()) if len(names) == 1 else ("", names)
                numbers = steps.get(row.row_index, ())
                step = numbers[0] if len(numbers) == 1 else ""
                rows.append(PlanRow(row.row_index, where, operation, values, sheet, {name: column.header_col for name, column in columns.items()}, between, step))
            if printed:
                self._join_operations(rows[first:], op, seam)
        self.check_scan_coverage(rows)
        return rows

    def check_scan_coverage(self, rows: list[PlanRow]) -> None:
        # The selected sheets are a subset of the original. A scanned table with
        # an unresolved header can disappear before the row iterator even starts.
        if self.doc.file_version_id in self.facts._transcribed:
            manifest = self.facts._readable[self.doc.file_version_id][1]
            tables = {page.page for page in manifest.transcribed if any(reading.tables for reading in page.readings)}
            covered = {self.facts.page_of(row.sheet.ws, row.row, row.columns["工序名称"]) for row in rows}
            if omitted := tables - covered:
                pages = "、".join(map(str, sorted(omitted)))
                self.facts.limitation += f"第{pages}页扫描表格未能绑定控制计划行，无法确认核对范围完整。"

    def _join_operations(self, rows: list[PlanRow], op: int, seam: dict[int, tuple[str, str]]) -> None:
        """Join an explicit parenthetical continuation only at a page boundary within one numbered operation."""
        for i, right in enumerate(rows[1:], 1):
            left = rows[i - 1]
            if not left.operation or not left.step or not re.fullmatch(r"\([^)]+\)", _fold(right.operation)):
                continue
            page = self.facts.page_of(left.sheet.ws, left.row, op)
            if not page or self.facts.page_of(right.sheet.ws, right.row, op) != page + 1:
                continue
            links = [r for r in seam if left.row < r < right.row]
            if any(number and number != compact(left.step) or not compact(left.operation).endswith(fragment) for number, fragment in (seam[r] for r in links)):
                continue
            if (compact(right.step) or next((seam[r][0] for r in links if seam[r][0]), "")) != compact(left.step):
                continue
            start, end = i - 1, i + 1
            while start and (rows[start - 1].step, rows[start - 1].operation) == (left.step, left.operation):
                start -= 1
            while end < len(rows) and (rows[end].step, rows[end].operation) == (right.step, right.operation):
                end += 1
            name = left.operation + right.operation
            for row in rows[start:end]:
                row.operation, row.step = name, left.step
                row.operation_rows = (left.row, *links, right.row)

    @staticmethod
    def _cells(sheet: Sheet, row: int, width: int) -> frozenset[tuple[int, str]]:
        return frozenset((cell.col_index, compact(cell.value())) for cell in sheet.scan_non_empty(row_min=row, row_max=row, col_min=1, col_max=width))

    @staticmethod
    def spanned(row: PlanRow, *names: str) -> str:
        """The row's text in `names`, a blank cell inside a merged one reading the merged cell's value."""
        texts = []
        for name in names:
            value = row.cells.get(name, "")
            if not value and name in row.columns and row.sheet is not None:
                merged = row.sheet.ctx.ops.get_detailed_merge_info(row.sheet.ws, row.row, row.columns[name])
                if merged:
                    value = str(row.sheet.cell(merged.min_row, merged.min_col).value() or "").strip()
            texts.append(value)
        return " ".join(texts)

    def at(self, row: PlanRow, *names: str) -> str:
        """The row's place for a basis; its cells in `names` become this clause's evidence."""
        for name in names:
            if row.sheet is not None and name in row.columns:
                for r in row.operation_rows if name in ("工序名称", "CP工序号") and row.operation_rows else (row.row,):
                    self.cite(row.sheet, r, row.columns[name])
        return row.where

    def graphic_in_blank(self, rows: list[PlanRow], name: str) -> str | None:
        """Where a blank `name` cell of a PDF original is filled by a picture or strokes (or cannot be placed on its page)."""
        for row in rows:
            if compact(row.cells.get(name)) in _PLACEHOLDERS and name in row.columns and self.drawn(row.sheet, row.row, row.columns[name]) is not False:
                return self.at(row, name)
        return None

    def plan_column(self, ctx: RuleContext, name: str) -> bool:
        """Whether every control plan sheet heads the column `name`."""
        return all(name in self.plan_columns(sheet, self.section(sheet, "控制计划区")) for sheet in self.plan_sheets(ctx))

    def header_texts(self, ctx: RuleContext) -> list[str]:
        """Heading cells around each control plan header row."""
        texts = []
        for sheet in self.plan_sheets(ctx):
            header = self.section(sheet, "控制计划区").resolved.header_row
            _rows, width = sheet_extent(sheet)
            texts += [compact(cell.value()) for cell in sheet.scan_non_empty(row_min=header - 3, row_max=header + 2, col_min=1, col_max=width)]
        return texts

    def pdf_part_fields(self, item: AuditInput) -> list[tuple[str, Place]]:
        """A cover can carry the only explicit part field outside the converted detail tables."""
        from audit.checker_lib.uaes.special_characteristics import written_parts

        if Path(item.file_url).suffix.lower() != ".pdf":
            return []
        return [(number, Place.at(f"第{where['page']}页", self.facts.reads.record(where, raw, version_of(item)))) for number, where, raw in written_parts(item.file_url)]

    def part_number(self, ctx: RuleContext) -> str:
        """The single value of the document's explicit part-number header, not a drawing/name field."""
        aliases = dict(resources.INDEPENDENT_HEADER_FIELDS)["零件号"]
        sheets = [(sheet, self.section(sheet, "控制计划区").resolved.header_row - 1) for sheet in self.plan_sheets(ctx)]
        fields = [(value, place) for sheet, stop in sheets for value, place in self._fields(sheet, aliases, stop=stop)]
        fields.extend(self.pdf_part_fields(self.target))
        parts = {number for value, _ in fields for number in _parts(value)}
        if parts:
            self.part_places = [place for value, place in fields if _parts(value)]
        else:
            named = [(parts_in(value), place) for sheet, stop in sheets for value, place in self._fields(sheet, resources.NAME_FIELDS_WITH_PART, stop=stop)]
            parts = {part for numbers, _ in named for part in numbers}
            self.part_places = [place for numbers, place in named if numbers]
            if len(parts) == 1:
                for place in self.part_places:
                    self.facts.named(place)
        if len(parts) != 1:
            written = "、".join(sorted(parts)) or "无"
            raise unable(f"控制计划表头未能读出唯一的零件号（读到：{written}），尚不能按同零件号配对同批次文件，需人工复核。")
        return next(iter(parts))

    def part_mismatch(self, label: str, mine: str, item: AuditInput, parts: set[str], anchors: list[tuple[str, EvidenceSource]]) -> None:
        """Use corroborated identity for replacement and retain both operands of an unresolved conflict."""
        own = tuple(source for place in self.part_places for source in self.anchor(place))
        left = next((s for s in own if mine in s.excerpt), None)
        peer_version = version_of(item)
        for value in sorted(parts):
            point_id = f"part-mismatch:{label}:{peer_version}:{value}"
            right = next((s for part, s in anchors if part == value and value in s.excerpt), None)
            if left is None or right is None:
                sources = tuple(dict.fromkeys((*own, *(s for _, s in anchors))))
                self.peers.append(UnreadGap(point_id=point_id, merge_scope="batch", scope_label="零件号", reason=f"控制计划与《{label}》的零件号未能在两份原件中分别定位。", sources=sources))
                continue
            if (
                len(parts) == 1
                and part_number_in_excerpt(value, right.excerpt)
                and has_batch_part_consensus(self.batch, own_version=self.doc.file_version_id, own_part=mine, peer_version=peer_version, peer_part=value, case_sensitive=True)
            ):
                self.wrong_documents(label, mine, own, [(value, right)])
                continue
            self.peers.append(PartPair(point_id, label, Read(mine, left), Read(value, right)))

    def counterpart(self, ctx: RuleContext, kind: str, label: str, document: Any, mine: str, *, required: bool = True) -> tuple[Any | None, str]:
        """Select the original for this part. Record supply or identity findings only for required files."""
        files = self.batch_files(kind)
        if not files:
            if required:
                self.need(label, part=mine)
            return None, f"同批次没有{label}"
        same, other, unknown = [], [], []
        mismatches = []
        for item in files:
            parts, anchors = self.parts_of(ctx, item, document)
            name = original_name(item)
            if parts == {mine}:
                same.append(item)
            elif mine in parts:
                unknown.append(f"{name}（件号不唯一：{'、'.join(sorted(parts))}）")
            elif parts:
                other.append(f"{name}（零件号{'、'.join(sorted(parts))}）")
                mismatches.append((item, parts, anchors))
            else:
                unknown.append(name)
        if len(same) > 1:
            raise unable(f"同批次有多份零件号为{mine}的{label}，尚不能确定按哪一份核对，需人工复核。")
        if same and not unknown:
            return same[0], ""
        if unknown:
            raise unable(f"同批次{label}{'、'.join(unknown)}未能读出零件号，尚不能确认是否与本控制计划（{mine}）同零件号，需人工复核。")
        if required:
            for item, parts, anchors in mismatches:
                self.part_mismatch(label, mine, item, parts, anchors)
        return None, f"源错配：同批次{label}{'、'.join(other)}与本控制计划零件号{mine}不同，没有同零件号的{label}"

    def parts_of(self, ctx: RuleContext, item: Any, document: Any) -> tuple[set[str], list[tuple[str, EvidenceSource]]]:
        """Only the document's explicit identity role establishes its submitted part."""
        aliases = dict(resources.INDEPENDENT_HEADER_FIELDS)["零件号"]
        with self.reading(item, document.PDF_SPECS, tuple(sheet.canonical_name for sheet in document.DOCUMENT[0])):
            sheets = [s for layout in document.DOCUMENT[0] for s in Table(ctx).find_sheets(layout.canonical_name)]
            # A purchase plan without the optional PGQP1 sheet can still identify itself on its cover.
            sheets = sheets or [Sheet(ctx, ws) for ws in ctx.workbook.worksheets]
            parts: set[str] = set()
            anchors: list[tuple[str, EvidenceSource]] = []
            for sheet in sheets:
                ends = []
                for section in document.DOCUMENT[1]:
                    try:
                        ends.append(sheet.section(section.canonical_name).resolved.header_row)
                    except ReadAbort as stop:
                        if not (stop.missing or stop.unread):
                            raise
                # Without a readable detail table retain explicit header facts; never scan unlabelled IDs.
                end = min(ends) - 1 if ends else None
                for value, where in self._fields(sheet, aliases, stop=end):
                    if _label_cell(value):
                        continue
                    parsed = _parts(value)
                    parts.update(parsed)
                    anchors.extend((part, anchor) for anchor in self.anchor(where) for part in parsed)
            for part, where in self.pdf_part_fields(item):
                parts.add(part)
                anchors.extend((part, anchor) for anchor in self.anchor(where))
            return parts, anchors

    def plan_type(self, ctx: RuleContext) -> tuple[list[str], list[str], str, tuple[EvidenceSource, ...]]:
        """(checked options, options whose mark is unreadable, where): a form checkbox or marks written in a cell."""
        path = str(self.doc.path)
        sheets = self.plan_sheets(ctx)
        checked, unseen, places = {}, [], []
        sources: list[EvidenceSource] = []
        plain = {"样件", "试生产", "量产", "sop", "prototype", "pre-launch", "prelaunch", "production"}
        for sheet in sheets:
            header = self.section(sheet, "控制计划区").resolved.header_row
            for value, place in self._fields(sheet, resources.PLAN_TYPE_LABELS, stop=header - 1):
                if _fold(value) in plain:
                    checked[_plan_stage(value)] = value
                    places.append(self.facts.named(place))
                    sources.extend(self.anchor(place))
                elif value and not any(mark in value for mark in _MARKS):
                    unseen.append(value)
            if path.lower().endswith((".xlsx", ".xlsm")):
                labels = ctx.ops.get_checkbox_labels(sheet.ws, path) or []
                for caption, state in labels:
                    if (stage := _plan_stage(caption)) and state:
                        checked[stage] = caption
                        places.append(f"“{sheet.title}”类型复选框")
                        sources.append(self.facts.reads.record({"kind": "xlsx_sheet", "sheet": sheet.title}, None))
            _, width = sheet_extent(sheet)
            for cell in sheet.scan_non_empty(row_min=1, row_max=header, col_min=1, col_max=width):
                raw = unicodedata.normalize("NFKC", str(cell.value()))
                options = re.findall(rf"([{_MARKS}])\s*([^{_MARKS}]+)", raw)
                if len(options) < 2 or not any(_plan_stage(text) for _, text in options):
                    continue
                source = self.facts.cite(sheet, cell.row_index, cell.col_index, read_original_text=True)
                if source.kind == "structure" and path.lower().endswith(".pdf"):
                    raw = unicodedata.normalize("NFKC", source.excerpt)
                    options = re.findall(rf"([{_MARKS}])\s*([^{_MARKS}]+)", raw)
                    if len(options) < 2:
                        unseen.append("原页的类型选项")
                        continue
                lead = raw[: raw.find(options[0][0])]
                if _plan_stage(lead):
                    unseen.append(lead.strip())
                for mark, text in options:
                    if mark not in _UNCHECKED:
                        checked[_plan_stage(text) or text] = text.strip()
                sources.append(source)
                places.append(f"“{sheet.title}”{cell.ws.cell(cell.row_index, cell.col_index).coordinate}")
        return list(checked.values()), unseen, "、".join(places), tuple(sources)

    def operations(self, ctx: RuleContext) -> list[str]:
        return [name for name in dict.fromkeys(row.operation for row in self.plan(ctx)) if name]

    def counterpart_sheets(self, ctx: RuleContext, name: str, label: str) -> list[Sheet]:
        sheets = Table(ctx).find_sheets(name)
        if not sheets:
            raise unable(f"同批次{label}未能读出表格（未定位到其表头），检查程序未能比对，需人工复核。")
        return sheets

    @staticmethod
    def characteristic_rows(section):
        """Enumerate the important-list detail by its item, never by whether its requirement contains digits."""
        return pgqp1.characteristic_rows(section, optional=("公差规格", "对应工序", "特性等级"))

    @staticmethod
    def characteristic(row):
        def text(role):
            return str(row.value(role) or "").strip() if role in row.columns else ""

        name, sc = text("特性项目"), text("特殊特性")
        # When the form provides a separate tolerance, the SC cell is its class, never its tolerance.
        separate = "公差规格" in row.columns
        if not separate and (not sc or re.fullmatch(r"sc(?:/[12])?|cc|[1235sd★※]", _fold(sc))) and (inline := _tolerance(name)):
            return name, inline, text("对应工序"), text("特性等级") or sc
        return name, text("公差规格") if separate else sc, text("对应工序"), text("特性等级") or (sc if separate else "")

    def pg_sections(self, ctx, plan, *names, optional=False):
        """A stitched PDF can put the process list and the characteristic list on different sheets."""
        sheets = Table(ctx).find_sheets("PGQP1")
        found = False
        for sheet in sheets:
            sections = {}
            for name in ("U08关键工序区", "重要特性区", "U08特性标识区"):
                try:
                    sections[name] = sheet.section(name)
                except ReadAbort as stop:
                    if not stop.missing:
                        raise
            matching = [sections[n] for n in names if n in sections]
            if names[0] == "重要特性区" and "U08特性标识区" in sections and ("U08特性标识区" not in names or len(matching) != 1):
                raise unable(f"PGQP1“{sheet.title}”的重要特性表头不能唯一对应，需人工复核。")
            if not matching:
                if optional:
                    height, width = sheet_extent(sheet)
                    if not any(
                        any(t in compact(c.value()) for t in ("importantcharacterlist", "重要特性", "sc/特殊特性", "measuringequipment测量设备"))
                        for c in sheet.scan_non_empty(row_min=1, row_max=height, col_min=1, col_max=width)
                    ):
                        continue
                if Path(plan.file_url).suffix.lower() == ".pdf" and sections:
                    markers = ("specialprocess", "关键工序") if names[0] == "U08关键工序区" else ("importantcharacterlist", "重要特性")
                    height, width = sheet_extent(sheet)
                    if not any(any(t in compact(c.value()) for t in markers) for c in sheet.scan_non_empty(row_min=1, row_max=height, col_min=1, col_max=width)):
                        continue
                raise unable(f"工作表“{sheet.title}”中未能定位{names[0]}的表头，检查程序未能读取，需人工复核。")
            found = True
            yield sheet, matching[0]
        if not found and not optional:
            raise unable(f"PGQP1中未能定位{names[0]}的表头，检查程序未能读取，需人工复核。")

    def pg_process_rows(self, sheet: Sheet, section):
        """A merged title repeated at a page boundary can cross the process-name column."""
        name = "U08PGQP1工艺"
        col = section.column(name).header_col
        header = section.resolved.header_row
        for row in section.rows(name, "U08PGQP1工艺描述"):
            merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row.row_index, col)
            if merged and merged.min_col < col and merged.min_row > header:
                first = merged.min_row
                page = self.facts.page_of(sheet.ws, first, col)
                if page and self.facts.page_of(sheet.ws, first - 1, col) != page and any(compact(sheet.cell(r, col).value()) == compact(row.value(name)) for r in range(1, header)):
                    continue
            yield row

    def important(self, ctx, plan, *, opened=None):
        items = []
        with self.reading(plan, pgqp1.PDF_SPECS, tuple(sheet.canonical_name for sheet in pgqp1.DOCUMENT[0])):
            for sheet, section in self.pg_sections(ctx, plan, "重要特性区", "U08特性标识区"):
                if section.resolved.section_name == "U08特性标识区":
                    header = section.resolved.header_row
                    if not any(
                        "importantcharacterlist" in compact(c.value()) or "重要特性清单" in compact(c.value())
                        for c in sheet.scan_non_empty(row_min=max(1, header - 3), row_max=max(1, header - 1), col_min=1, col_max=sheet_extent(sheet)[1])
                    ):
                        raise unable("PGQP1未能确认独立标识列所属的重要特性清单，需人工复核。")
                    marks = 0
                    for row in section.rows("U08特性项目", "U08特性标识"):
                        item_col, mark_col = (row.columns[k].header_col for k in ("U08特性项目", "U08特性标识"))
                        # Do not reuse the text of a merged page heading or of the following section as a mark.
                        span = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row.row_index, mark_col)
                        if span and span.min_col <= item_col <= span.max_col:
                            if re.match(r"^\s*\d+[.、]\s*[^\d]", str(sheet.ws.cell(span.min_row, span.min_col).value or "")):
                                break
                            continue
                        name = str(row.value("U08特性项目") or "").strip()
                        mark = str(sheet.ws.cell(row.row_index, mark_col).value or "").strip()
                        if _fold(mark) in _PLACEHOLDERS and self.drawn(sheet, row.row_index, mark_col) is False:
                            continue
                        marks += 1
                        location = self.page_region(sheet, row.row_index, mark_col)
                        where = f"第{location[0]}页" if location else sheet.title
                        place = Place.of(f"{where}第{row.row_index}行", sheet, row.row_index, item_col)
                        symbol = Place.of("", sheet, row.row_index, mark_col)
                        spec = _tolerance(name)
                        if not _independent_name(name, spec) or _fold(mark) in _PLACEHOLDERS:
                            reason = f"PGQP1{where}第{row.row_index}行未能同时读清特性名和标识"
                            if opened is None:
                                raise unable(reason + "，需人工复核。")
                            opened.append(reason)
                            continue
                        items.append((name, spec, place, "", mark, (symbol,)))
                    if not marks:
                        raise unable("PGQP1重要特性清单未读到可定位的特性标识，需人工复核。")
                    continue
                for row in self.characteristic_rows(section):
                    name, spec, op, grade = self.characteristic(row)
                    if name:
                        place = Place.of(f"第{row.row_index}行", sheet, row.row_index, row.columns["特性项目"].header_col)
                        keys = tuple(Place.of("", sheet, row.row_index, row.columns[key].header_col) for key in ("公差规格", "特殊特性", "特性等级") if key in row.columns)
                        items.append((name, spec, place, op, grade, keys))
        return items

    def missing_plan_table(self, item: AuditInput, quote: str) -> None:
        """A complete search inside a submitted plan establishes a missing table."""
        key = f"missing-table:{version_of(item)}:PGQP1"
        sheets = [Sheet(self.scope, ws) for ws in self.scope.workbook.worksheets]
        regions = [checked_text_range(self, sheet, 1, 1, *sheet_extent(sheet)) for sheet in sheets]
        searched = tuple(s for s in regions if s is not None)
        self.peers.append(PlanTableSearch(key, quote, len(sheets), searched))

    def plan_only(self, ctx: RuleContext, *, table_quote: str) -> tuple[Any | None, str]:
        try:
            mine = self.part_number(ctx)
        except ReadAbort as stop:
            if not stop.unread or self.batch_files(_PGQP1):
                raise
            self.need("采购件质量计划（PGQP1）")
            return None, "同批次没有采购件质量计划（PGQP1）独立文件"
        item, why = self.counterpart(ctx, _PGQP1, "采购件质量计划（PGQP1）", pgqp1, mine)
        if item is None:
            return None, why
        with self.reading(item, pgqp1.PDF_SPECS, tuple(sheet.canonical_name for sheet in pgqp1.DOCUMENT[0])):
            if not Table(ctx).find_sheets("PGQP1"):
                if gap := self.facts.coverage_gap(item):
                    raise unable(gap)
                self.missing_plan_table(item, table_quote)
                return None, "同批次采购件质量计划中没有PGQP1表"
        return item, ""

    def prefetch(self, item, places):
        """Read all requested regions with one open document."""
        import fitz

        path = str(item.file_url)
        version = version_of(item)
        clips = {(page, tuple(area)): area for page, area in places if (version, page, tuple(area)) not in self._pdf_dimensions}
        if not clips:
            return
        with fitz.open(path) as pdf:
            for (page, bounds), area in clips.items():
                fact, location = read_dimension(pdf[page - 1], area, version=version)
                text = dimension_text(fact)
                self._pdf_dimensions[(version, page, bounds)] = location, None if text is None else (text, _dimension_key(text), (fact.frame or "").strip(), fact.name)

    def pictured(self, item, sheet, row, columns, *, locate=False):
        """[(dimension, key, frame, literal name)] of the pictures inside the cells `columns` of one converted PDF row, each read once.

        With `locate`, only where those pictures are: [(page, area)]."""
        import fitz

        path = str(item.file_url)
        version = version_of(item)
        pages = self._pdf_pictures
        out, seen = [], set()
        for column in columns:
            place, _ = self.facts.pdf_cell(sheet.ws, row, column)
            if place is None:
                return None
            page_number, box = place
            if (path, page_number) not in pages:
                with fitz.open(path) as pdf:
                    pages[(path, page_number)] = pdf[page_number - 1].get_image_info()
            cell = fitz.Rect(box)
            for picture in pages[(path, page_number)]:
                shape = fitz.Rect(picture["bbox"])
                if (page_number, tuple(picture["bbox"])) in seen or not abs(shape) or abs(shape & cell) < 0.5 * abs(shape) or abs(shape) > 0.5 * abs(cell) * 4:
                    continue
                seen.add((page_number, tuple(picture["bbox"])))
                area = shape + (-2, -2, 2, 2)
                if locate:
                    out.append((page_number, area))
                    continue
                self.prefetch(item, [(page_number, area)])
                locator, found = self._pdf_dimensions[(version, page_number, tuple(area))]
                self.facts.reads.record(locator, found[0] if found else "未能辨认", version, visual=True)
                out.append(found or ("", "", "", None))
        return out

    def symbol_marks(self, item, sheet, section):
        """{row: legend text} of flow chart rows whose characteristic number cell holds a picture the chart's own legend explains.

        None when the original is no workbook package or has no characteristic number column. A picture is explained by
        the legend when the same picture is placed outside the operation rows with words beside it; only a legend that
        names a characteristic ("特性") makes the picture a characteristic mark."""
        path = str(item.file_url)
        if not path.lower().endswith((".xlsx", ".xlsm")):
            return None
        header = section.resolved.header_row
        _height, width = sheet_extent(sheet)
        numbers = [column for column in range(1, width + 1) if "特性编号" in _fold(sheet.ws.cell(header, column).value)]
        if not numbers:
            return None
        operations = {row.row_index for row in section.rows("U08过程描述")}
        pictures = anchored_pictures(path, sheet.title)
        legend = {}
        for row, first, last, picture in pictures:
            if row in operations or row <= header:
                continue
            words = next((str(sheet.ws.cell(row, column).value).strip() for column in range(last + 1, min(width, last + 6) + 1) if str(sheet.ws.cell(row, column).value or "").strip()), "")
            if words:
                legend.setdefault(picture, words)
        out = {}
        for row, first, _last, picture in pictures:
            if row in operations and first in numbers:
                meaning = legend.get(picture)
                out.setdefault(row, []).append(meaning)
        return out

    def sample_column(self, sheet):
        """The column of the control plan's sample size (SAMPLE SIZE / 样本容量 / 数量), or None."""
        section = self.section(sheet, "控制计划区")
        header = section.resolved.header_row
        _rows, width = sheet_extent(sheet)
        heads = {}
        for cell in sheet.scan_non_empty(row_min=max(1, header - 3), row_max=header + 1, col_min=1, col_max=width):
            heads.setdefault(cell.col_index, []).append(compact(cell.value()))
        for column, texts in sorted(heads.items()):
            joined = "".join(texts)
            if any(word in joined for word in ("样本容量", "samplesize", "样本数", "抽样数量", "容量")) or ("sample" in joined and "size" in joined) or "数量" in texts:
                return column
        return None

    def racetrack_legend(self, sheet):
        """Read an explicit definition, never a symbol in one record beside a method in another."""
        height, width = sheet_extent(sheet)
        for c in sheet.scan_non_empty(row_min=1, row_max=height, col_min=1, col_max=width):
            text = _fold(c.value())
            if "※" not in text:
                continue
            r, col = c.row_index, c.col_index
            end = col
            if re.fullmatch(r"(?:图例|符号说明|说明)[:：]?※[:：]?", text) and col < width:
                end = col + 1
                text += _fold(sheet.cell(r, end).value())
            if re.search(r"(?:^|图例|符号说明|说明|[，,;；。]):?※(?:代表|表示|为|指|=|:)(?:跑道尺寸|跑道特性|需进行过程能力研究|需spc管控)(?:$|[，,;；。])", text):
                return self.window(sheet, r, col, r, end)
        return ()

    def pgqp1_capability(self, ctx, plan):
        """Only the process/machine study or SPC column can assert this obligation, not the SC or gauge column."""
        with self.reading(plan, pgqp1.PDF_SPECS, tuple(sheet.canonical_name for sheet in pgqp1.DOCUMENT[0])):
            for sheet, section in self.pg_sections(ctx, plan, "重要特性区", optional=True):
                rows = list(self.characteristic_rows(section))
                if not rows:
                    continue
                header = section.resolved.header_row
                cols = [
                    c.col_index
                    for c in sheet.scan_non_empty(row_min=header, row_max=min(header + 2, rows[0].row_index - 1), col_min=1, col_max=sheet_extent(sheet)[1])
                    if any(label in _fold(c.value()) for label in ("process/machinecapabilitystudy", "过程/设备能力研究", "过程能力研究")) or _fold(c.value()) == "spc"
                ]
                for row in rows:
                    name, spec, _, _ = self.characteristic(row)
                    for col in cols:
                        if _fold(sheet.cell(row.row_index, col).value()) not in {"是", "yes", "true", "√", "✓", "☑", "■", "x", "1", "要求", "spc"}:
                            continue
                        key = "公差规格" if "公差规格" in row.columns else "特殊特性"
                        yield name, spec, tuple(Place.of("", sheet, row.row_index, c) for c in (row.columns["特性项目"].header_col, row.columns[key].header_col, col))

    def supplier_monitoring(self, ctx, part):
        """The referenced F-NE-035 field needs both its original AA address and its monitoring heading."""
        controls = []
        selected = set()
        for item in self.batch_files("过程特殊特性清单", "特殊特性清单", "T12"):
            with self.reading(item, special_list.PDF_SPECS, ("特殊特性清单",)):
                for sheet in Table(ctx).find_sheets("特殊特性清单"):
                    section = sheet.section("特殊特性区")
                    header = section.resolved.header_row
                    identities = [(value, place) for value, place in self._fields(sheet, special_list.PART_NUMBER, stop=header - 1)]
                    parts = {p for value, _ in identities for p in _parts(value)}
                    if parts and part not in parts:
                        continue
                    rows = list(section.rows("特性名称", "特性值", optional=("零件",)))
                    if not rows:
                        continue
                    end = rows[0].row_index - 1
                    cells = sheet.scan_non_empty(row_min=1, row_max=end, col_min=1, col_max=sheet_extent(sheet)[1])
                    forms = [c for c in cells if "f-ne-035" in _fold(c.value())]
                    if not forms and "f-ne-035" not in _fold(sheet.title):
                        continue
                    heads = [c for c in cells if "供应商监控要求" in _fold(c.value())]
                    if len(heads) != 1 or heads[0].col_index != 27 or Path(item.file_url).suffix.lower() == ".pdf":
                        raise unable("F-NE-035供应商监控要求不能唯一定位到原表AA列。")
                    for row in rows:
                        if "零件" in row.columns:
                            if _parts(str(row.value("零件") or "")) != {part}:
                                continue
                            identity = (Place.of("", sheet, row.row_index, row.columns["零件"].header_col),)
                        elif parts == {part}:
                            identity = tuple(place for _, place in identities)
                        else:
                            raise unable("F-NE-035未能确定对应零件号。")
                        selected.add(item.audit_id)
                        places = (*identity, *(Place.of("", sheet, c.row_index, c.col_index) for c in (*forms, *heads)))
                        cols = (row.columns["特性名称"].header_col, row.columns["特性值"].header_col, 27)
                        original = (*places, *(Place.of("", sheet, row.row_index, col) for col in cols))
                        controls.append((str(row.value("特性名称") or ""), str(row.value("特性值") or ""), str(sheet.cell(row.row_index, 27).value() or ""), original))
        if len(selected) > 1:
            raise unable("同件号有多份F-NE-035，无法确定本轮适用版本。")
        return controls

    def pgqp1_sampling(self, ctx, plan, unbound: list[tuple[EvidenceSource, ...]], *, optional=False):
        """(name, spec, place, sampling text) of each PGQP1 important characteristic: its process control cells."""
        items = []
        with self.reading(plan, pgqp1.PDF_SPECS, tuple(sheet.canonical_name for sheet in pgqp1.DOCUMENT[0])):
            for sheet, section in self.pg_sections(ctx, plan, "重要特性区", "U08特性标识区", optional=optional):
                header = section.resolved.header_row
                _height, width = sheet_extent(sheet)
                if section.resolved.section_name == "U08特性标识区":
                    # The marking and measurement roles alone do not identify a sampling frequency.
                    roles = section.columns("U08特性项目", "U08特性标识", "U08测量方法")
                    unbound.append(sites(*(cell_site(self, sheet, header, c.header_col) for c in roles.values())))
                    continue
                rows = list(self.characteristic_rows(section))
                end = min(header + 2, rows[0].row_index - 1) if rows else header + 2
                headers = [(c, _fold(c.value())) for c in sheet.scan_non_empty(row_min=max(1, header - 1), row_max=end, col_min=1, col_max=width)]
                # PGQP1 separates process inspection from presentation of quality data. Bind subheadings to the parent band.
                process = [c for c, t in headers if t in {"过程控制", "processcontrol", "processcontrol过程控制"}]
                delivery = {c.col_index for c, t in headers if "数据递交" in t or "presentationq-data" in t}
                spans = [sheet.ctx.ops.get_detailed_merge_info(sheet.ws, c.row_index, c.col_index) for c in process]
                bands = [(s.min_col, s.max_col) for s in spans if s and s.max_col > s.min_col]
                every, other = set(), set()
                for cell, text in headers:
                    col = cell.col_index
                    if col in delivery or bands and not any(left <= col <= right for left, right in bands):
                        continue
                    if "100%" in text:
                        every.add(col)
                    elif text in {"其他", "other", "others", "其它", "检验频率", "检验频次", "抽样频率", "过程检验频率", "过程检验频次", "inspectionfrequency"}:
                        other.add(col)
                if len(every) > 1 or len(other) > 1:
                    raise unable(f"PGQP1“{sheet.title}”有多个过程检验频率候选列，不能确定对应关系。")
                if not every and not other:
                    raise unable(f"PGQP1“{sheet.title}”重要特性清单中未能定位过程控制（100%检验／其他）列，检查程序未能读取样本容量与频率，需人工复核。")
                every_col, other_col = next(iter(every), None), next(iter(other), None)
                for row in rows:
                    name, spec, _, _ = self.characteristic(row)
                    if not name:
                        continue
                    mark = compact(sheet.cell(row.row_index, every_col).value()) if every_col is not None else ""
                    if mark in _PLACEHOLDERS or mark in {"否", "no", "false", "□", "☐", "✗", "0"} or _asserted_term(mark, _EVERY) is False and any(t in mark for t in _EVERY):
                        full = ""
                    elif mark in {"是", "yes", "true", "√", "✓", "☑", "■", "x", "1"} or _asserted_term(mark, _EVERY) is True:
                        full = "100%检验；"
                    else:
                        full = f"100%检验栏：{mark}；"  # an unread interpretation is not an affirmative check
                    other_text = str(sheet.cell(row.row_index, other_col).value() or "").strip() if other_col is not None else ""
                    place = Place.of(f"第{row.row_index}行", sheet, row.row_index, row.columns["特性项目"].header_col)
                    operands = tuple(Place.of("", sheet, row.row_index, col) for col in (every_col, other_col) if col is not None)
                    key = "公差规格" if "公差规格" in row.columns else "特殊特性"
                    spec_place = Place.of("", sheet, row.row_index, row.columns[key].header_col)
                    items.append((name, spec, place, spec_place, operands, full + other_text))
        return items

    def _audit_rows(self, ctx, plan, *, required=True):
        """Bind project + description under the same product audit heading, not subsequent numbered sections."""
        rows = []
        item_labels = set(map(compact, pgqp1_counterpart.PRODUCT_AUDIT_ITEM))
        content_labels = set(map(compact, pgqp1_counterpart.PRODUCT_AUDIT_CONTENT))
        with self.reading(plan, pgqp1.PDF_SPECS, tuple(sheet.canonical_name for sheet in pgqp1.DOCUMENT[0])):
            for sheet in Table(ctx).find_sheets("PGQP1"):
                height, width = sheet_extent(sheet)
                cells = sheet.scan_non_empty(row_min=1, row_max=height, col_min=1, col_max=width)
                lines: dict[int, list[Cell]] = {}
                for cell in cells:
                    lines.setdefault(cell.row_index, []).append(cell)
                titles = {}
                for r, line in lines.items():
                    if len(line) != 1:
                        continue
                    text = compact(line[0].value())
                    numbered = re.match(r"^\d+[.、](?=\D)", text)
                    label = re.sub(r"^\d+[.、]?", "", text)
                    usual = any(label.startswith(compact(t)) for t in pgqp1_counterpart.PRODUCT_AUDIT_TITLE)
                    # A joint dimension/type-test title locates a table. It cannot classify an individual row.
                    if usual or (numbered and FULL_DIMENSION.search(label) and any(t in label for t in TYPE_TEST)):
                        titles[r] = True
                    elif numbered:
                        span = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, r, line[0].col_index)
                        if span and span.max_col > span.min_col:
                            titles[r] = False
                for start, audit_heading in titles.items():
                    if not audit_heading:
                        continue
                    end = next((r for r in titles if r > start), height + 1)
                    headings = next((line for r, line in lines.items() if start < r < end and any(compact(c.value()) in item_labels for c in line)), [])
                    items = [c for c in headings if compact(c.value()) in item_labels]
                    descriptions = [c for c in headings if compact(c.value()) in content_labels]
                    if len(items) != 1 or len(descriptions) != 1:
                        raise unable("PGQP1产品审核要求的项目、内容描述两列表头未能完整定位。")
                    head, desc = items[0], descriptions[0]
                    columns = {"项目": head.col_index, "内容": desc.col_index}
                    for c in headings:
                        if _fold(c.value()) in {"频率", "频次", "周期", "检验频率", "检验周期", "执行周期", "frequency", "frequency/频率"}:
                            if "周期" in columns:
                                raise unable("PGQP1产品审核要求有多列周期，无法确定执行周期。")
                            columns["周期"] = c.col_index
                    self.cite(sheet, start, lines[start][0].col_index)
                    for col in columns.values():
                        self.cite(sheet, head.row_index, col)
                    for r in range(head.row_index + 1, end):
                        fields = {}
                        for key, c in columns.items():
                            merge = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, r, c)
                            cell = sheet.ws.cell(merge.min_row, merge.min_col) if merge else sheet.ws.cell(r, c)
                            if merge and merge.min_col <= min(head.col_index, desc.col_index) and merge.max_col >= max(head.col_index, desc.col_index):
                                raise unable(f"PGQP1第{r}行横跨项目和内容两栏，不能拆为独立的项目和描述。")
                            if cell.value is not None and str(cell.value).strip():
                                fields[key] = str(cell.value)
                                self.cite(sheet, r, c)
                        if fields:
                            row_place = Place.of(f"PGQP1「{sheet.title}」第{r}行", sheet, r, head.col_index if "项目" in fields else desc.col_index)
                            field_places = tuple(Place.of("", sheet, r, c) for key, c in columns.items() if key in fields)
                            rows.append((row_place, fields, field_places))
        if required and not rows:
            raise unable("未取得PGQP1产品审核要求表的可读项目行，不能据此断言没有定义试验。")
        return rows

    @staticmethod
    def heading_at(section, role: str) -> str | None:
        """Written text immediately above the resolved column; preserve merged headings."""
        column = section.columns(optional=(role,)).get(role)
        if column is None:
            return None
        sheet = Sheet(section.ctx, section.resolved.ws)
        header = section.resolved.header_row
        for row in range(header, max(0, header - 3), -1):
            value = str(sheet.cell(row, column.header_col).value() or "").strip()
            if value:
                return value
        return ""

    def sources_by_identity(self, kinds, *, required, tables, table_quote=None):
        """Select same-part files. Which kinds are required and which table limits the comparison are caller data.

        A required table in a submitted plan has its own searched scope."""
        ctx = self.scope
        absent, notes = [], []
        for kind, (label, _) in kinds.items():
            if not self.batch_files(kind):
                if kind in required:
                    absent.append(label)
                else:
                    notes.append(f"同批次没有{label}，{tables[kind]}缺件只在包级计一次，本条不重复计")
        missing = [f"同批次没有{'、'.join(absent)}独立文件"] if absent else []
        try:
            mine = self.part_number(ctx)
        except ReadAbort as stop:
            if stop.unread and missing:
                for label in absent:
                    self.need(label)
                return {}, missing, notes, []
            raise
        for label in absent:
            self.need(label, part=mine)
        found, unknown = {}, []
        for kind, (label, layout) in kinds.items():
            if not self.batch_files(kind):
                continue
            try:
                item, why = self.counterpart(ctx, kind, label, layout, mine, required=kind in required)
            except ReadAbort as stop:
                if not stop.unread:
                    raise
                unknown.append(stop.message.removesuffix("，需人工复核。").rstrip("。"))
                continue
            if item is None:
                if kind in required:
                    missing.append(why)
                else:
                    notes.append(f"{why}，{tables[kind]}缺件只在包级计一次，本条不重复计")
                continue
            if heading := tables.get(kind):
                with self.reading(item, layout.PDF_SPECS, tuple(sheet.canonical_name for sheet in layout.DOCUMENT[0])):
                    if not Table(ctx).find_sheets(heading):
                        if gap := self.facts.coverage_gap(item):
                            unknown.append(gap)
                        elif table_quote and kind in required:
                            self.missing_plan_table(item, table_quote)
                            missing.append(f"同批次{label}中没有{heading}表")
                        else:
                            notes.append(f"同批次{label}中没有{heading}表，{heading}部分不在本条比对范围")
                        continue
            found[kind] = item
        return found, missing, notes, unknown

    def header_windows(self, sheets: list[Sheet]) -> tuple[list[tuple[Sheet, int, int]], tuple[PdfPage, ...]]:
        """A stitched sheet can repeat the form. Bound each occurrence by its own original column headings."""
        headers = [(sheet, 1, self.section(sheet, "控制计划区").resolved.header_row - 1) for sheet in sheets]
        if self.doc.path.suffix.lower() != ".pdf":
            return headers, ()
        import fitz

        windows: dict[int, tuple[Sheet, int, int]] = {}
        regions: dict[int, PdfPage] = {}
        with fitz.open(self.doc.path) as pdf:
            for sheet, _, end in headers:
                section = self.section(sheet, "控制计划区")
                cols = [section.column(role).header_col for role in ("工序名称", "评价测量技术")]
                headings = [compact(sheet.cell(end + 1, c).value()) for c in cols]
                if not all(headings):
                    return headers, ()
                for row in range(end + 1, sheet_extent(sheet)[0] + 1):
                    if [compact(sheet.cell(row, c).value()) for c in cols] != headings:
                        continue
                    process, method = (self.page_region(sheet, row, c) for c in cols)
                    if not process or not method or process[0] != method[0]:
                        return headers, ()
                    number = process[0]
                    page = pdf[number - 1]
                    bottom = min(process[1][1], method[1][1])
                    if page.rotation or not 0 < bottom < page.rect.height:
                        return headers, ()
                    region = PdfPage(page=number, region=(0, 0, page.rect.width, bottom))
                    if number in regions:
                        if regions[number] != region:
                            return headers, ()
                        continue
                    merges = [sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, c) for c in cols]
                    stop = min(m.min_row if m else row for m in merges) - 1
                    start = stop + 1
                    while start > 1 and (area := self.page_region(sheet, start - 1, cols[0])) and area[0] == number:
                        start -= 1
                    if start > stop:
                        return headers, ()
                    windows[number] = sheet, start, stop
                    regions[number] = region
            if len(windows) != len(pdf):
                return headers, ()
        return list(windows.values()), tuple(regions.values())

    def header_slots(self, regions: tuple[PdfPage, ...], roles: list[str]) -> tuple[list[VisualReading], ReadAbort | None]:
        fields = {role: f"此页控制计划表头是否设有“{role}”的独立填写格，空格也算有。只有标题、没有值区，或只写在别的字段里算没有。看不全表头、标签或格线不清填 null。" for role in roles}
        observations = []
        if fields:
            for region in regions:
                reading, error = read_visual_fields(self.target, fields, native=False, region=region)
                self.facts.reads.include_visual(reading)
                if error:
                    return [], error
                observations.append(reading)
        return observations, None

    def _fields(self, sheet, aliases, *, start=1, stop=None):
        """An explicit field label and the inline value or a directly aligned field area."""
        rows, cols = sheet_extent(sheet)
        end = min(rows, stop) if stop is not None else rows
        for cell in sheet.scan_non_empty(row_min=start, row_max=end, col_min=1, col_max=cols):
            label = str(cell.value()).strip()
            whole, inline = header_label(label, aliases)
            # Some forms put the entered value on a second line of the same box. Read a
            # placeholder there before considering a neighbouring field or a signature.
            caption, placeholder = _boxed_placeholder(label)
            if caption and header_label(caption, aliases) == (True, ""):
                whole, inline = True, placeholder
            if not whole:
                continue
            row, col = cell.row_index, cell.col_index
            ops, ws = sheet.ctx.ops, sheet.ws
            merge = ops.get_detailed_merge_info(ws, row, col)
            edge, base = (merge.max_col, merge.max_row) if merge else (col, row)
            origin = ws.cell(row, col)
            if inline:
                yield inline, Place.of(f"“{sheet.title}”{origin.coordinate}", sheet, row, col)
                continue
            # A populated next field takes precedence over a blank spacer, but never cross a label.
            adjacent = []
            for y, x in ((row, edge + 1), (base + 1, col)):
                if y > end or x > cols:
                    continue
                nxt = ws.cell(y, x)
                if _label_cell(nxt.value) or _boxed_placeholder(nxt.value)[0]:
                    continue
                if x > col and row > start and re.search(r"/\(?\d{3,5}[)-]*\d{6,}", _fold(nxt.value)):
                    # Contact details can be below a multiline contact header, beside the plan number.
                    if any("电话" in _fold(c.value) or "phone" in _fold(c.value) for c in ws[row - 1][:x]):
                        continue
                adjacent.append(nxt)
            present = next((candidate for candidate in adjacent if candidate.value not in (None, "")), None)
            slot = present if present is not None else next((candidate for candidate in adjacent if candidate.has_style), None)
            if slot is not None:
                yield "" if slot.value is None else str(slot.value).strip(), Place.of(f"“{sheet.title}”{slot.coordinate}", sheet, slot.row, slot.column)

    def _history(self, ctx):
        """Find dates in the original revision log, including a separate worksheet or footer."""
        seen = False
        records = []
        for ws in ctx.workbook.worksheets:
            sheet = Sheet(ctx, ws)
            title = any(token in _fold(ws.title) for token in _HISTORY)
            seen |= title
            for index, row in sheet.written_rows():
                labels = [_fold(cell.value) for cell in row]
                title |= any(any(token in label for token in _HISTORY) for label in labels)
                seen |= title
                if not any(_cjk(label) in _HISTORY_CONTENT or label in _HISTORY_CONTENT for label in labels) and not title:
                    continue
                date_cols = [cell.column for cell, label in zip(row, labels, strict=True) if label in _HISTORY_DATE or _cjk(label) in _HISTORY_DATE]
                if len(date_cols) != 1:
                    continue
                content_cols = [cell.column for cell, label in zip(row, labels, strict=True) if label in _HISTORY_CONTENT or _cjk(label) in _HISTORY_CONTENT]
                if not content_cols and not any(label in ("版本", "版本号", "version", "rev.no.") for label in labels):
                    continue
                seen = True
                col = date_cols[0]
                # Many logs put the labels below the body. Follow the side(s) with an aligned date,
                # and stop before another table or unrelated text. An unread date in a record
                # leaves the last revision unresolved instead of skipping the record.
                local = {}
                for direction in (1, -1):
                    cursor = index + direction
                    while 1 <= cursor <= ws.max_row:
                        entry = ws.cell(cursor, col)
                        when = _date(entry.value)
                        if when is None:
                            if content_cols and any(ws.cell(cursor, c).value not in (None, "") for c in content_cols):
                                return History("unread")
                            break
                        local[cursor] = when
                        cursor += direction
                chronology = [local[i] for i in sorted(local)]
                if chronology not in (sorted(chronology), sorted(chronology, reverse=True)):
                    return History("unread")
                records.extend((when, Place.of(f"“{sheet.title}”{ws.cell(i, col).coordinate}", sheet, i, col)) for i, when in local.items())
                title = False
        if records:
            newest, place = max(records, key=lambda record: record[0])
            return History("read", newest, place)
        if seen:
            return History("empty")
        path = str(self.doc.path)
        if not path.lower().endswith((".xlsx", ".xlsm")):
            return History("unread")  # a converted PDF or BIFF sheet could omit drawn records
        with zipfile.ZipFile(path) as archive:
            if any(name.startswith("xl/drawings/") for name in archive.namelist()):
                return History("unread")
        return History("absent")

    def _drawing_spreadsheet(self, ctx, item, *, places=None):
        """Each title field's values; "part_label" holds the places of every part-number label, filled or not."""
        data: dict[str, set[str]] = {key: set() for key in (*_DRAWING_FIELDS, "part_label")}
        registered = any(peer.audit_id == item.audit_id for peer in related_files(self.batch, self.target.audit_id, ("图纸", "drawing"), customer="UAES"))
        with self.reading(item, drawing_for_materials.PDF_SPECS, tuple(sheet.canonical_name for sheet in drawing_for_materials.DOCUMENT[0])):
            sheets = [Sheet(ctx, ws) for ws in ctx.workbook.worksheets]
            drawings = [sheet for sheet in sheets if self._has_sheet_heading(sheet, DRAWING_TITLE)]
            for sheet in drawings or (sheets if registered else []):
                for key, aliases in _DRAWING_FIELDS.items():
                    for value, place in self._fields(sheet, aliases):
                        if key == "part":
                            data["part_label"].add(str(place))
                        if value:
                            data[key].add(value)
                            self.facts.named(place)
                            if places is not None:
                                places.setdefault(key, []).append((value, place))
        return data

    def _drawing_pdf(self, item):
        import fitz

        path = str(item.file_url)
        data = {key: set() for key in _DRAWING_FIELDS}
        with fitz.open(path) as drawing:
            page = drawing[0]
            for line in printed_text(page).splitlines():
                for key, aliases in _DRAWING_FIELDS.items():
                    present, value = header_label(line, aliases)
                    if present and value:
                        data[key].add(value)
            if data["part"] and data["name"] and data["project"] and (data["review"] or data["issue"] or data["drawn"]):
                self._drawing_witness(item, page.rect * page.derotation_matrix, data, visual=False)
                return data
            area = fitz.Rect(page.rect.x1 * 0.50, page.rect.y1 * 0.47, page.rect.x1, page.rect.y1)
            image = page.get_pixmap(dpi=min(230, int(2400 * 72 / area.width)), clip=area).tobytes("png")
            original_area = area * page.derotation_matrix
        facts = transcribe_field(image, _TITLE_PROMPT, DrawingTitle, "图纸当前版标题栏", location=PdfPage(page=1, region=tuple(original_area)), version=version_of(item)).model_dump()
        for key in data:
            if value := facts.get(key):
                data[key].add(value.strip())
        self._drawing_witness(item, original_area, data, visual=True)
        return data

    def _drawing_witness(self, item, area, data, *, visual):
        version = str((getattr(item, "file_metadata", None) or {}).get("file_version_id") or item.audit_id)
        self.facts.reads.record(
            {"kind": "pdf_region", "page": 1, "bbox": list(area), "coordinate_system": "pdf_points_unrotated"},
            "；".join(f"{aliases[0]}：{'、'.join(sorted(data[key]))}" for key, aliases in _DRAWING_FIELDS.items() if data[key]),
            version,
            visual=visual,
        )

    def drawing_identity(self, ctx, item) -> tuple[str, set[str], str]:
        """(kind, the material number a same-round drawing states, how it was read): "drawing", "parts_list" (not a
        drawing) or "open". A PDF is read from its title block like every other UAES clause (materials.drawing_pages);
        a workbook from its labelled cells. Without a 物料编号/零件号 field the 图号 states it (identity.drawing_parts)."""
        cache = self.__dict__.setdefault("_drawing_identity_cache", {})
        key = version_of(item)
        if key not in cache:
            suffix = Path(str(item.file_url)).suffix.lower()
            try:
                if suffix == ".pdf":
                    pages = drawing_pages(
                        item, read_image=self.transcribe, witness=self.facts.reads.record, cache=self.__dict__.setdefault("_drawing_pages", {}), until_drawing=True, located_roles=True
                    )
                    kind, numbers, where, field = drawing_identity(pages)
                    cache[key] = (kind, numbers, field if kind == "drawing" else where)
                    if kind == "drawing":
                        record = next(page for page in pages if page["kind"] == "drawing")
                        anchor = record.get("sites", {}).get("part_number" if record.get("part_field") else "number")
                        if anchor:
                            self._drawing_identity_sites()[key] = [(number, anchor) for number in numbers]
                elif suffix in {".xlsx", ".xlsm", ".xls"}:
                    places: dict[str, list[tuple[str, Place]]] = {}
                    data = self._drawing_spreadsheet(ctx, item, places=places)
                    numbers = drawing_parts(data["part"], data["drawing_number"], part_field=bool(data["part_label"]))
                    field = "物料编号/零件号" if data["part_label"] else "图号（没有物料编号/零件号栏）"
                    cache[key] = ("drawing", numbers, field) if len(numbers) == 1 else ("open", set(), f"{original_name(item)}的{field}未能唯一读出")
                    if len(numbers) == 1:
                        role = "part" if data["part_label"] else "drawing_number"
                        self._drawing_identity_sites()[key] = [(value, anchor) for value, place in places.get(role, ()) if "".join(value.split()) in numbers for anchor in self.anchor(place)]
                else:
                    cache[key] = ("open", set(), f"{original_name(item)}不是可读取标题栏的格式")
            except ReadAbort as stop:
                # A technical read failure stays one; only an unread identity leaves the drawing open.
                if not stop.unread:
                    raise
                cache[key] = ("open", set(), stop.message)
        return cache[key]

    def _drawing_identity_sites(self) -> dict[str, list[tuple[str, EvidenceSource]]]:
        return self.__dict__.setdefault("_drawing_identity_evidence", {})

    def wrong_drawings(self, part: str, part_sources: tuple[EvidenceSource, ...], drawings: list[AuditInput]) -> None:
        self.wrong_documents("图纸", part, part_sources, (candidate for item in drawings for candidate in self._drawing_identity_sites().get(version_of(item), ())))

    def drawing_inventory(self, ctx, *, columns, required=True):
        """One same-part independent drawing with an explicitly complete native inventory; a drawing of this round is of
        the same project unless both write different projects (identity.other_project)."""
        candidates = candidate_files(self.batch, self.target.audit_id, ("图纸", "drawing"), customer="UAES")
        if not candidates.items:
            if required:
                self.need("图纸")
            return False, "同批次未提交图纸独立文件。", []
        workbook_headers = [(sheet, self.section(sheet, "控制计划区").resolved.header_row - 1) for sheet in self.plan_sheets(ctx)]
        part_labels = dict(resources.INDEPENDENT_HEADER_FIELDS)["零件号"]
        part_fields = [(v, place) for sheet, end in workbook_headers for v, place in self._fields(sheet, part_labels, stop=end) if _fold(v) not in _PLACEHOLDERS]
        if len({v for v, _ in part_fields}) != 1:
            raise unable("控制计划物料编号未能唯一确定，不能核对图纸特性。")
        part = part_fields[0][0]
        projects = {v for sheet, end in workbook_headers for v, _ in self._fields(sheet, resources.PROJECT_LABELS, stop=end) if _fold(v) not in _PLACEHOLDERS}
        identities = {item.audit_id: self.drawing_identity(ctx, item) for item in candidates.items}
        # Only layout spaces are ignored when comparing part numbers.
        drawings = [item for item in candidates.items if identities[item.audit_id][0] != "parts_list"]
        lists = "（已排除零件清单" + "、".join(f"“{original_name(item)}”" for item in candidates.items if item not in drawings) + "）" if len(drawings) < len(candidates.items) else ""
        if not drawings:
            if required:
                self.need("图纸", part=part)
            return False, f"同批次未提交图纸独立文件{lists}。", []
        if all(identities[item.audit_id][0] == "drawing" and "".join(part.split()) not in identities[item.audit_id][1] for item in drawings):
            others = [(original_name(item), sorted(identities[item.audit_id][1]), identities[item.audit_id][2]) for item in drawings]
            if required:
                own = tuple(source for _, place in part_fields for source in self.anchor(place))
                self.wrong_drawings(part, own, drawings)
            listed = "、".join(f"“{title}”（{field}{'、'.join(parts)}）" for title, parts, field in others)
            return False, f"同批次没有物料编号“{part}”的图纸独立文件：同批图纸{listed}与控制计划物料编号不同{lists}，请提交本零件的图纸。", []
        unresolved, matched = [], []
        for item in candidates.items:
            if identities.get(item.audit_id, ("",))[0] == "parts_list":
                continue
            title = original_name(item)
            source_path = str(item.file_url)
            if Path(source_path).suffix.lower() not in {".xlsx", ".xlsm"}:
                unresolved.append(f"{title}图纸标注不是已知完整结构表，尚不能逐项读取")
                continue
            with self.reading(item, drawing_for_materials.PDF_SPECS, tuple(sheet.canonical_name for sheet in drawing_for_materials.DOCUMENT[0])):
                sheets = [Sheet(ctx, ws) for ws in ctx.workbook.worksheets]
                labelled = [v for s in sheets for v, _ in self._fields(s, _DRAWING_FIELDS["part"])]
                numbers = [v for s in sheets for v, _ in self._fields(s, _DRAWING_FIELDS["drawing_number"])]
                i_part = drawing_parts(labelled, numbers, part_field=bool(labelled))
                i_project = {v for s in sheets for v, _ in self._fields(s, resources.PROJECT_LABELS) if v}
                if (i_part and "".join(part.split()) not in i_part) or other_project(projects, i_project):
                    continue
                if same_unique(i_part, ("".join(part.split()),), key=str) is not True:
                    unresolved.append(f"{title}未能定位明确的同物料身份")
                    continue
                inventory = [s for s in sheets if self._has_sheet_heading(s, _DRAWING_TABLES)]
                if len(inventory) != 1:
                    unresolved.append(f"{title}未能定位唯一完整图纸特殊特性明细")
                    continue
                # A tabular restatement cannot certify completeness if its native shapes could
                # cover columns the control plan would rely on. Do not equate text with graphics.
                locations = self.sheet_drawings(inventory[0])
                if locations is None or locations:
                    unresolved.append(f"{title}包含未逐项核实的图形标注")
                    continue
                features = self._structured_features(inventory[0], columns)
                if features is None:
                    unresolved.append(f"{title}明细的逐项特性名称、规格或要求不完整")
                    continue
                matched.append((title, features))
        if len(matched) == 1 and not unresolved:
            return True, matched[0][0], matched[0][1]
        if matched or unresolved:
            raise unable("无法唯一读取同物料图纸的全部特殊特性：" + "；".join(unresolved[:3] or ["同批存在多份图纸明细，版本未能唯一核对"]) + "。")
        if required:
            self.need("图纸", part=part)
        return False, f"同批次未提交同项目、物料号“{part}”的图纸独立文件。", []

    def _has_sheet_heading(self, sheet, titles):
        # An explicit title may be printed on the sheet rather than used as its tab name.
        # Only a stand-alone top heading qualifies; never treat a detail row or note as a completeness declaration.
        if _fold(sheet.title) in titles:
            return True
        for _, row in sheet.written_rows():
            filled = [cell for cell in row if _fold(cell.value)]
            if filled:
                if len(filled) != 1 or _fold(filled[0].value) not in titles:
                    return False
                self.facts.cite(sheet, filled[0].row, filled[0].column)
                return True
        return False

    def _structured_features(self, sheet, mandatory):
        rows = sheet.written_rows()
        for _, row in rows:
            candidates = {key: [cell.column for cell in row if _fold(cell.value) in synonyms] for key, synonyms in _DRAWING_TABLE_COLUMNS.items()}
            if all(len(candidates[key]) == 1 for key in mandatory):
                columns = {key: positions[0] for key, positions in candidates.items() if len(positions) == 1}
                break
        else:
            return None
        read, declared_empty = [], False
        for index, _ in rows:
            cells = {key: sheet.ws.cell(index, col) for key, col in columns.items()}
            text = {key: str(cell.value).strip() if cell.value is not None else "" for key, cell in cells.items()}
            if not any(text.values()):
                continue
            name, spec, cpk = text["name"], text["specification"], text.get("cpk")
            if name in {"无", "没有特殊特性"} and not spec and not cpk:
                declared_empty = True
                continue
            if _fold(name) in _PLACEHOLDERS or _fold(spec) in _PLACEHOLDERS or "cpk" in mandatory and not cpk:
                return None
            self.cite(sheet, index, columns["specification"])
            if "cpk" in mandatory:
                self.cite(sheet, index, columns["cpk"])
            places = tuple(Place.of("", sheet, index, columns[key]) for key in mandatory)
            read.append(DrawingFeature(name, spec, cpk, f"“{sheet.title}”{cells['specification'].coordinate}", places))
        return None if (not read and not declared_empty) or (read and declared_empty) else read
