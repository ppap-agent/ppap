"""UAES U07: PFMEA clause checks; restrict special-characteristic coverage to the current material's own rows."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from functools import cached_property
from pathlib import Path
from typing import Any, Literal
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from documents.table.address import ref
from documents.table.reader import visual_region

from audit.checker_lib.uaes.diagnostic_sites import drawing_rows, examined_range, native_pdf_locator, readable_text
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.flowchart import placed_drawings
from audit.checker_lib.uaes.identity import labelled_number, other_project, pair_identity, parts_in
from audit.checker_lib.uaes.resources import combine, flowchart, pgqp1, special_list
from audit.checker_lib.uaes.resources import pfmea as resources
from audit.checker_lib.uaes.table_read import TableRead, read_tables
from audit.checker_lib.uaes.tables import PLACEHOLDER_WORDS, ScanSheet, required_section, sheet_extent
from audit.checker_lib.uaes.visual import DrawnDimension, dimension_text, read_dimension, shown_number
from audit.checker_lib.uaes.workbook_drawings import native_text_table
from audit.contracts import AuditInput, EvidenceSource, UnavailableSourceError
from audit.engine.rule_engine import ReadAbort, RuleContext, Sheet, Table
from audit.engine.rule_engine.context import unable
from audit.engine.rule_engine.contracts import ColumnModel
from audit.models import ModelObservation, NormalizedBox
from audit.proofs import SearchHit
from audit.tools import survey
from audit.tools.batch import has_unavailable_counterpart, original_name, unidentified_files, version_of
from audit.tools.compare import compact, normalized_text_key
from audit.tools.read import FormInputError, evidence_source, labelled_values
from audit.tools.row_fields import agreed_header_roles, header_roles, header_rows
from audit.tools.scan_transcription import UNREADABLE


class ClippedHeading(ModelObservation):
    role: Literal["company", "form_title"]
    visible_text: str


class HistoryGap(ModelObservation):
    role: Literal["header", "appendix", "revision", "annotation", "unknown"]
    location: str


class HistoryLayout(ModelObservation):
    anchor: str
    illustrations: list[Literal["legend", "logo", "signature", "stamp", "selection", "grid", "diagram", "other"]]
    clipped_headings: list[ClippedHeading]
    case_notes: list[str]
    unclear: list[HistoryGap]


class PageHistoryLayout(HistoryLayout):
    signed_revision: NormalizedBox | None


@dataclass(frozen=True)
class PdfHistory:
    citation_scope: tuple[EvidenceSource, ...]
    revision: SearchHit | None
    revision_headings: tuple[EvidenceSource, ...]


_HISTORY_LAYOUT = (
    "这是分区截取的表格，已另行检查单元格文字。本次只核对选区内的图形、手写内容、批注及历史案例来源。"
    "anchor 在同一格同一行选最清晰的连续二到四个汉字逐字抄录。没有中文才抄单一原文词组，不跨格拼接、不改拼写。"
    "illustrations 逐项记图例或特性符号 legend、标志 logo、签字 signature、印章 stamp、勾选框 selection、纯表格线或底纹 grid、"
    "当前工序分析中的零件示意图或尺寸图 diagram、其他 other。示意图如带有历史案例线索仍须摘录。"
    "case_notes 只摘录引用实际过往问题、其他产品经验、客户投诉、8D 或与此有关的疑似线索的原话。"
    "本件的编号、名称、人员、日期、版本、栏目标题、当前失效后果假设本身不是历史案例。"
    "仅公司名 company 或表单标题 form_title 自身被截断或与框线重叠时，clipped_headings 逐项抄可读的连续原文。"
    "unclear 记录无法排除历史引用的位置及角色：表头 header、附录 appendix、履历或修订说明 revision、批注 annotation，"
    "用途不明、遮挡其他文字且无法排除案例线索时填 unknown。仅核对案例引用，不需要解释失效分析中的尺寸符号或零件编号、"
    "推断当前失效后果是否实际发生或辨认签字姓名。不要猜测选区外的内容。各项无对应内容用空数组。"
)

_PAGE_HISTORY = _HISTORY_LAYOUT + (
    "另查本页修订履历，数据可能在表头上方。signed_revision 只框出修订记录中修改人（作成或 Made by）栏的手写签名图。"
    "以第一张完整页面左上角为原点，返回签名图的[左,上,右,下]，水平和垂直各按整页的 0 至 1000 表示。"
    "不用局部放大图坐标，不辨认姓名，不抄日期、版本或修改内容。不能用批准人、审核人或编制区签名代替。未见或不确定填 null。"
)


# A special characteristic list is frozen under its document type or its UAES preset code.
_LISTS, _PGQP1 = ("过程特殊特性清单", "T12"), "E12"


# Product owner, 2026-12-04: "Part No产品编号" and "客户 P/N" are 零件号; "产品编号" alone, "所属产品编号", a bare English
# "Product No." and a supplier's own number ("FORYOU P/N", a label naming 供应商/供方/Org./内部/Internal) are not.
_PART_LABELS = ("零件号", "件号", "零件编号", "零件号码", "物料编号", "客户零件号", "Part Number", "Part No", "产品件号 Part No.", "Part No产品编号", "客户 P/N")


_PROJECT_LABELS = ("项目", "项目名称", "项目号", "UAES项目编号", "车型项目")


_LESSONS = ("经验教训", "lessons learned", "历史问题", "客户抱怨", "过往失效案例", "类似产品问题")


_TEMPLATE_WORDS = ("例如", "示例", "请填写", "填写指南")


_SCORES = {"严重度": "S", "频度": "O", "探测度": "D"}


@dataclass(frozen=True)
class ScoreLayout:
    header: int
    current: dict[str, int]
    actions: dict[str, int]


def _scan_score_layout(sheet: ScanSheet) -> ScoreLayout | None:
    """Read the two role inventories independently. No other panel supplies a missing heading."""

    def normalized(label: str) -> str:
        text = normalized_text_key(label)
        if "control" in text and "detection" in text:
            return "controlsdetection"
        return {"s": "sev", "o": "occ", "d": "det", "ap": "actionpriority"}.get(text, text)

    def heading(label: str, other: str) -> str:
        # A lone abbreviation amid illegible glyphs or an ambiguous translation
        # needs a full role in the independent reading of this very cell.
        text = normalized_text_key(label)
        peer = normalized_text_key(other)
        for role, letter in _SCORES.items():
            if not any(alias in peer for alias in resources.SCAN_HEADERS[role]):
                continue
            if text.strip("■") == letter.lower() or (role == "严重度" and text.startswith(("影響度", "重要度"))):
                return label + role
        return label

    headings = {key: (heading(a, b), heading(b, a)) for key, (a, b) in sheet.alternatives.items()}
    candidates: dict[int, dict[str, list[int]]] = {}
    for row, column, roles in agreed_header_roles(headings, resources.SCAN_HEADERS, normalize=normalized, exclude={"探测度": ("control", "控制", "方法", "手段")}):
        if len(roles) > 1 and set(roles) != {"责任人", "目标日期"}:
            continue
        merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, column)
        if merged and merged.min_col != merged.max_col and roles != ("措施结果",):
            continue  # A group caption cannot assign a field to its leftmost child.
        for role in roles:
            candidates.setdefault(row, {}).setdefault(role, []).append(column)
    headers = [(row, fields) for row, fields in candidates.items() if fields.keys() & {"失效模式", "失效起因", "失效后果"} and (len(fields) >= 4 or len(fields) >= 3 and fields.keys() & {"RPN", "AP"})]
    if len(headers) != 1:
        return None
    header, positions = headers[0]
    # A shared main heading ends where its vertically merged labels end.
    anchors = {col for name in ("失效模式", "失效起因", "失效后果") for col in positions.get(name, ())}
    bottom = min((m.max_row for m in sheet.ws.merged_cells.ranges if m.min_row == header and m.min_col in anchors), default=header)
    for row in range(header + 1, bottom + 1):
        for role, more in candidates.get(row, {}).items():
            for col in more:
                # "Detection" underneath "Process Controls" names the control,
                # not the score. Do not bind a subheading without its parent.
                assigned = role
                if role in _SCORES:
                    parent = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, header, col)
                    key = (header, parent.min_col if parent else col)
                    group = sheet.alternatives.get(key)
                    if not group:
                        continue
                    if role == "探测度" and all("control" in compact(label) or "控制" in label for label in group):
                        assigned = "探测控制"
                    elif not all(any(word in normalized(label) for word in (*resources.SCAN_HEADERS["措施结果"], "评分", "ratings")) for label in group):
                        continue
                positions.setdefault(assigned, []).append(col)
    # An unread initial score must never be backfilled by the only legible
    # occurrence of that heading in the action results.
    separators = [col for role in ("建议措施", "责任人", "目标日期", "采取的措施", "措施结果") for col in positions.get(role, ())]
    if len(positions.get("RPN", ())) > 1:
        separators.append(min(positions["RPN"]) + 1)
    stop = min(separators, default=0)
    current: dict[str, int] = {}
    actions: dict[str, int] = {}
    for role, columns in positions.items():
        before = [col for col in columns if col < stop or (not stop and role in ("失效模式", "失效起因", "失效后果", "预防控制", "探测控制"))]
        if len(before) == 1:
            (actions if role in ("RPN", "AP") else current)[role] = before[0]
        if role in ("建议措施", "责任人", "目标日期", "采取的措施") and len(columns) == 1:
            actions[role] = columns[0]
    if taken := actions.get("采取的措施"):
        for role, label in _SCORES.items():
            after = [col for col in positions.get(role, ()) if col > taken]
            if len(after) == 1:
                actions[label + "'"] = after[0]
    return ScoreLayout(bottom, current, actions) if current else None


def meaningful(value: Any) -> str:
    """Comparable text; a cell holding only punctuation (", ," on a repeated page header) reads blank."""
    text = compact(value)
    return text if re.search(r"[0-9a-z一-鿿]", text) else ""


def own_class(name: Any) -> str:
    """A category appended to a numbered characteristic name: "71#平行度5" is 5, "72#位置度3,5" is 3,5."""
    match = re.search(r"^\s*\d+#.*[一-鿿]\s*(\d+(?:\s*[,，]\s*\d+)*)\s*$", str(name or ""))
    return match.group(1) if match else ""


@dataclass
class Item:
    """One failure item row of a PFMEA table; blank cells continue the item above as the form writes them."""

    sheet: Sheet
    row: int
    values: dict[str, str] = field(default_factory=dict)
    columns: dict[str, int] = field(default_factory=dict)
    unresolved: frozenset[str] = frozenset()
    score_sites: dict[str, EvidenceSource] = field(default_factory=dict)
    scan_layout: ScoreLayout | None = None

    def where(self) -> str:
        return f"PFMEA“{self.sheet.title}”第{self.row}行"

    def scored(self) -> bool:
        return any(self.values.get(name) for name in _SCORES)


@dataclass(frozen=True)
class Characteristic:
    """A counterpart row keeps its original role, ownership and matching keys together."""

    label: str
    row: int
    name: Place
    spec: str
    mark: str | None
    role: Literal["product", "process", "plan"]
    operation: str = ""
    owner: EvidenceSource | None = None
    uncertain_scope: bool = False

    @property
    def where(self) -> str:
        return f"{self.label}第{self.row}行"


@dataclass
class PdfStepItem:
    page: int
    row: int
    values: dict[str, str]
    sources: dict[str, EvidenceSource]

    def where(self) -> str:
        return f"PFMEA第{self.page}页工序{self.values['工序号']}"


def _norm(value: Any) -> str:
    return "".join(unicodedata.normalize("NFKC", "" if value is None else str(value)).split()).casefold()


# The placeholder words PFMEA:2 lists; "□" and a black redaction block read as unfilled.
PLACEHOLDERS = {_norm(word) for word in (*PLACEHOLDER_WORDS, "□", "☐", "■", "█")}


# Bilingual forms can repeat the same absence in either language order.
_ABSENCE = re.compile(r"(?:无|没有|なし|none)(?:[:|/、]?(?:无|没有|なし|none))?")


_DATE = re.compile(r"\d{2,4}\s*[./\-年]\s*\d{1,2}(?:\s*[./\-月]\s*\d{1,2})?|\d{1,2}\s*[./月]\s*\d{1,2}\s*日?|\bW\d{1,2}\b|第\d+周", re.I)


def placeholder(value: Any) -> bool:
    return _norm(value) in PLACEHOLDERS


def substantive(value: Any) -> bool:
    text = _norm(value)
    return text not in PLACEHOLDERS and not _ABSENCE.fullmatch(text) and bool(re.search(r"[0-9a-z一-鿿]", text))


_SAFETY = {"cc", "sc/1", "1", "s", "★", "安全", "关键"}


_MAJOR = {"sc", "sc/2", "2", "d", "f", "重要", "主要", "跑道框"}


# Symbols the clauses themselves name: the two equivalence levels, YC/YS, and the independent codes 3 and 5.
_KNOWN = _SAFETY | _MAJOR | {"yc", "ys", "3", "5"}


_TOKEN = re.compile(r"sc/[12]|安全|关键|重要|主要|跑道框|[a-z]+|\d+|[^\s,，、;；/]")


def mark_tokens(value: Any) -> list[str]:
    # Codes written apart by a space are two codes (「3 5」 is 3 and 5, as 「3,5」), not one number.
    spaced = re.sub(r"(?<=\d)\s+(?=\d)", ",", unicodedata.normalize("NFKC", "" if value is None else str(value)))
    return _TOKEN.findall(_norm(spaced).replace("／", "/"))


def mark_class(value: Any) -> frozenset[str]:
    """The levels a mark states: safety/critical and major per the equivalence lists, any other code as itself."""
    out = set()
    for token in mark_tokens(value):
        out.add("安全/关键级" if token in _SAFETY else "重要/主要级" if token in _MAJOR else token)
    return frozenset(out)


def unknown_marks(value: Any) -> list[str]:
    return [token for token in mark_tokens(value) if token not in _KNOWN]


def local_classes(text: str) -> tuple[str, frozenset[str]] | None:
    """One explicit, affirmative symbol definition (not a characteristic value or an example)."""
    classes = r"(?:SC/[12]|CC|SC|YC|YS|[1235SDF★]|关键|安全|主要|重要|跑道框)"
    definition = re.fullmatch(
        rf"(?:图例[:：]?)?([A-Z][A-Z0-9_-]*)\s*(?:表示|代表|定义为|[:：=＝])\s*({classes})(?:特性)?(?:[，,]与\s*({classes})\s*等(?:价|同))?[。.]?",
        text.strip(),
        re.I,
    )
    if not definition or _norm(definition[1]) in _KNOWN:
        return None
    key, value, equivalent = definition.groups()
    levels = mark_class(value) | (mark_class(equivalent) if equivalent else frozenset())
    return _norm(key), levels


def resolved_class(value: Any, definitions: Mapping[str, frozenset[str]]) -> frozenset[str] | None:
    text = _norm(value)
    if text in definitions:
        levels = definitions[text]
        return levels if len(levels) == 1 else None
    return None if unknown_marks(value) else mark_class(value)


# Characteristic names: "71#平行度5", "79#-1螺栓孔距离3,5", "3#孔径  3,5（毛坯机加）".
_SERIAL = re.compile(r"^\s*\d+(?:\s*-\s*\d+)?\s*[#＃]\s*(?:-\s*\d+)?")


_CLASS_SUFFIX = re.compile(r"(?:[\s,，、]*(?:[1235]|cc|sc(?:/[12])?|yc|ys|★))+\s*(?=[（(]|$)", re.I)


def characteristic_name(value: Any) -> str:
    text = unicodedata.normalize("NFKC", "" if value is None else str(value)).split("\n")[0]
    text = _SERIAL.sub("", text)
    text = _CLASS_SUFFIX.sub("", text.strip())
    return _norm(text)


def tolerance(value: Any) -> str:
    text = _norm(value).replace("+/-", "±").replace("+-", "±")
    return re.sub(r"(?<![\d.])(?:\d*\.\d+)(?![\d.])", lambda n: shown_number(Decimal(n[0])), text)


def _flat(value: Any) -> str:
    return tolerance(value).replace(" ", "").replace("φ", "Φ").replace("⌀", "Φ").replace("ø", "Φ")


_STEP = re.compile(r"\d+(?:[.\-]\d+)*")


def step_ids(raw: object) -> tuple[str, ...]:
    """Read one explicit number or a list of numbers; never recover fragments from damaged identifiers."""
    text = unicodedata.normalize("NFKC", str(raw)).strip() if raw is not None else ""
    parts = tuple(re.split(r"\s*[/、,]\s*|\s+", text))
    return parts if all(_STEP.fullmatch(part) for part in parts) else ()


def operation_labels(text: str) -> set[str]:
    """Whole names and explicitly bilingual renderings, not arbitrary character/word fragments."""
    # A wrapped bilingual label is still one string in the same original cell.
    value = " ".join(unicodedata.normalize("NFKC", text).split())
    labels = {_norm(value)}
    # Only split two complete translations; do not discard an object, qualifier or sub-operation in a compound name.
    english = r"([a-z][a-z \-]*(?:/[a-z][a-z \-]*)*)"
    for pattern in (english + r"\s*([一-鿿]+)", r"([一-鿿]+)\s*" + english):
        if match := re.fullmatch(pattern, value, re.I):
            labels.update(_norm(x) for x in match.groups())
    return labels - {""}


RESOURCE = combine(resources.DOCUMENT, special_list.DOCUMENT, pgqp1.DOCUMENT, flowchart.DOCUMENT)


_LIST_FIELDS = (
    ColumnModel(canonical_name="清单工序", section_name="特殊特性区", aliases=("工序名称", "过程名称", "Process Name")),
    ColumnModel(canonical_name="过程特性值", section_name="特殊特性区", aliases=("过程特性值", "过程特性规格")),
    ColumnModel(canonical_name="过程特性类别", section_name="特殊特性区", aliases=("过程特殊特性符号", "过程特性符号", "过程特性类别")),
)


_FMEA_OPERATION = ColumnModel(canonical_name="分析工序", section_name="PFMEA失效区", aliases=("工序名称", "过程名称", "Process Name", "Operation Name"))


_BASE = RESOURCE


# Differently written names the product owner confirmed as the same operation (2026-11-24). Only these whole names.
_SAME_OPERATIONS = tuple(frozenset(operation_labels(name).pop() for name in group) for group in (("原材料检验", "原材料入库检验"), ("冲压", "模具冲压"), ("产品存储", "产品存放")))


def confirmed_same_operation(description: str, function: str) -> bool:
    source, target = operation_labels(description), operation_labels(function)
    return any(source & group and target & group for group in _SAME_OPERATIONS)


# Different processes the clause names explicitly (PFMEA:5, 2026-11-27): one written in the PFD, the other in
# the PFMEA row of that operation, leaves the operation uncovered. Each term must be written without the other.
_DIFFERENT_OPERATIONS = (("喷砂", "喷丸"),)


def different_operation(description: str, function: str) -> tuple[str, str] | None:
    """(PFD term, PFMEA term) when the two names state the two different processes the clause lists."""
    source, target = _norm(description), _norm(function)
    for pair in _DIFFERENT_OPERATIONS:
        for written, other in (pair, pair[::-1]):
            if written in source and other not in source and other in target and written not in target:
                return written, other
    return None


def action_failure_witness(description: str, function: str, mode: str) -> str | None:
    """For an aggregate row, use the source's own action-to-failure attribution, never a process-specific lookup."""
    source = operation_labels(description)
    actions = set().union(*(operation_labels(label) for label in re.split(r"[，,、；;]", function)))
    for entry in re.split(r"[；;\n]", mode):
        match = re.fullmatch(r"\s*([^:：]+)[:：]\s*(.+)", entry)
        if match and substantive(match[2]) and source & actions & operation_labels(match[1]):
            return f"PFD“{description}”，PFMEA“{function}”中该工艺的失效模式为“{entry.strip()}”"
    return None


def _field_key(text):
    return re.sub(r"[\s./]", "", str(text)).casefold()


_PART_FIELDS = {_field_key(x) for x in (*_PART_LABELS, *special_list.PART_NUMBER, "Part No/零件号", "零件号 Part No.")}


_PART_ROWS = _PART_FIELDS | {_field_key(x) for x in _BASE.columns["零件"].aliases} | {_field_key("产品名称/零件号 Name / Code")}


def _field_heading(raw: str) -> bool:
    return bool(re.search(r"(?:号|名称|日期|版本|签名|签字|\b(?:no\.?|number|name|date|revision|signature))\s*[:：]?$", raw, re.I))


def _number_field(value):
    """One written number; a field writing two numbers leaves the part undetermined (product owner, 2026-12-04)."""
    raw = str(value or "").strip()
    return raw if raw and pair_identity(raw) and not _field_heading(raw) and not re.search(r"[:：\n]", raw) and len(parts_in(raw)) <= 1 else None


class Rows(TableRead):
    section = staticmethod(required_section)
    # Tables of spreadsheets and PDFs; a Word original has no table this reader can load.
    SUPPORTED_EXTENSIONS = frozenset({".xlsx", ".xls", ".xlsm", ".pdf"})

    DOCUMENT_MODULE = resources

    def at(self, item: Item | PdfStepItem, *names: str) -> str:
        """The item's place for a basis; its cells in `names` become this clause's evidence."""
        if isinstance(item, PdfStepItem):
            self.facts.reads.include([item.sources[name] for name in names if name in item.sources])
            return item.where()
        for name in names:
            if name in item.columns:
                self.cite(item.sheet, item.row, item.columns[name])
        return item.where()

    def unreadable(self) -> str | None:
        if self.scope.workbook is None:
            return "PDF原件未能读出表格"
        if pages := self.unread_pages():
            return f"原件第{'、'.join(map(str, pages))}页扫描内容未读全"
        return None

    def sheets(self, ctx: RuleContext) -> list[Sheet]:
        sheets = Table(ctx).find_sheets("PFMEA") if ctx.workbook is not None else []
        if not sheets:
            reason = self.unreadable()
            raise unable(f"{reason + '，' if reason else ''}未能定位PFMEA失效分析表（失效模式、失效起因、严重度、频度、探测度表头），检查程序未能读取，需人工复核。")
        return sheets

    def score_in_row(self, item: Item, name: str, risk_column: int | None) -> EvidenceSource | None:
        """Split a vertically merged PDF score only where the original risk cell fixes the row's boundaries."""
        import fitz

        if not risk_column:
            return None
        score = self.page_region(item.sheet, item.row, item.columns[name])
        risk = self.page_region(item.sheet, item.row, risk_column)
        if not score or not risk or score[0] != risk[0]:
            return None
        column, row = fitz.Rect(score[1]), fitz.Rect(risk[1])
        if not column.y0 <= row.y0 < row.y1 <= column.y1 or row.height >= column.height:
            return None
        band = fitz.Rect(column.x0, row.y0, column.x1, row.y1)
        with fitz.open(self.doc.path) as doc:
            page = doc[score[0] - 1]
            if page.rotation or not page.rect.contains(band):
                return None
            words = page.get_text("words", clip=column)
            if [word[4] for word in words] != item.values[name].split():
                return None
            matches = [word for word in words if band.intersects(fitz.Rect(word[:4]))]
            if len(matches) != 1 or not band.contains(fitz.Rect(matches[0][:4])):
                return None
            return self.facts.reads.record(native_pdf_locator(page, band), matches[0][4])

    def score_items(self) -> tuple[list[Item], list[str]]:
        """Keep every gridded panel independent, including those with only some roles bound."""
        panels = self.facts.scan_sheets()
        if not panels:
            return self.items(self.scope, allow_unresolved=("失效后果", "预防控制", "探测控制")), []
        items: list[Item] = []
        gaps = [f"第{number}页的失效分析表未能读取。" for number in self.unread_pages()]
        for sheet in panels:
            layout = _scan_score_layout(sheet)
            if layout is None:
                gaps.append(f"{sheet.title}的失效分析表头或措施前后分界未读清。")
                continue
            columns = layout.current
            missing = [role for role in ("失效模式", "失效起因", "失效后果", "预防控制", "探测控制", *_SCORES) if role not in columns]
            if missing:
                gaps.append(f"{sheet.title}初始{'、'.join(missing)}列未能定位。")
            count = len(items)
            # A damaged divider may join one heading to a body cell. The
            # neighbouring columns can still have independent, readable rows.
            overhang = {m.min_col: m.max_row for m in sheet.ws.merged_cells.ranges if m.min_row <= layout.header < m.max_row}
            for row in range(layout.header + 1, sheet.ws.max_row + 1):
                # Read only actual anchors. An unresolved row cannot count as empty.
                if not any((row, col) in sheet.sites and sheet.ws.cell(row, col).value for col in columns.values()):
                    if any(sheet.ws.cell(row, col).value == UNREADABLE for col in columns.values()):
                        gaps.append(f"{sheet.title}第{row}行的明细格未能定位。")
                    continue
                bound = layout
                blocked = {col for col, end in overhang.items() if row <= end}
                if blocked:
                    bound = ScoreLayout(
                        layout.header,
                        {role: col for role, col in columns.items() if col not in blocked},
                        {role: col for role, col in layout.actions.items() if col not in blocked},
                    )
                    hidden = [name for name, col in (columns | layout.actions).items() if col in blocked]
                    if hidden:
                        gaps.append(f"{sheet.title}第{row}行的{'、'.join(hidden)}与表头分界未读清。")
                values = {role: str(self.raw(sheet, row, col) or "").strip() for role, col in bound.current.items()}
                unresolved = frozenset(role for role in ("失效后果", "预防控制", "探测控制") if values.get(role) == UNREADABLE)
                items.append(Item(sheet, row, values, bound.current, unresolved, scan_layout=bound))
            if len(items) == count:
                gaps.append(f"{sheet.title}未能定位失效明细行。")
        return items, gaps

    def items(self, ctx: RuleContext, *, allow_unresolved: tuple[str, ...] = (), by_step: bool = False) -> list[Item]:
        """Every failure item of every PFMEA table, the trailing legend/revision rows removed."""
        found: list[Item] = []
        for sheet in self.sheets(ctx):
            section = self.section(sheet, "PFMEA失效区")
            columns = section.columns(optional=tuple(spec.canonical_name for spec in resources.DOCUMENT[2]))
            if missing := [name for name in ("失效模式", *_SCORES) if name not in columns]:
                raise unable(f"PFMEA“{sheet.title}”未能定位{'、'.join(missing)}列，检查程序未能读取，需人工复核。")
            items: list[Item] = []
            previous: dict[str, str] = {}
            step_col = self.step_column(sheet) if by_step else None
            step = ""
            for row in section.rows_from(columns):
                if step_col and (written := _norm(self.raw(sheet, row.row_index, step_col))) and written != step:
                    # A new numbered operation cannot borrow an unmerged function or failure from its predecessor.
                    step, previous = written, {}
                cells, unresolved = {}, set()
                for name in columns:
                    try:
                        cells[name] = row.cell(name)
                    except ReadAbort as stop:
                        if not stop.unread or name not in allow_unresolved:
                            raise
                        unresolved.add(name)
                own = {name for name, cell in cells.items() if cell.row == row.row_index}
                # A score cell merged in from another column (a page banner, a revision-history line
                # under the table) means the row does not follow the table's columns: not a failure item.
                if any(cells[name].column != columns[name].header_col for name in _SCORES):
                    continue
                values = {name: meaningful(cell.value) and str(cell.value).strip() for name, cell in cells.items()}
                # A wrapped line of a merged item adds no mode, cause or score of its own.
                if not any(values[name] for name in ("失效模式", "失效起因", *_SCORES) if name in own):
                    continue
                if not values["失效模式"]:
                    # The scores of a mode belong to its effect: a new effect brings its own severity.
                    carried: tuple[str, ...] = ("功能", "要求", "失效模式", "失效后果")
                    if not values.get("失效后果") and "失效后果" not in unresolved:
                        carried += ("严重度",)
                    for name in carried:
                        if name in values and not values[name]:
                            values[name] = previous.get(name, "")
                if "失效起因" in values and not values["失效起因"]:
                    values["失效起因"] = previous.get("失效起因", "")
                    if not values["频度"]:
                        values["频度"] = previous.get("频度", "")
                for name in ("功能", "要求"):
                    if name in values and not values[name]:
                        values[name] = previous.get(name, "")
                previous = values
                items.append(Item(sheet, row.row_index, values, {name: column.header_col for name, column in columns.items()}, frozenset(unresolved)))
            found.extend(self.without_footer(sheet, items))
        if not found:
            raise unable("PFMEA没有可读取的失效分析行，不能按空范围判定，需人工复核。")
        return found

    def without_footer(self, sheet: Sheet, items: list[Item]) -> list[Item]:
        """Rows after the last scored item are a legend, revision history or sign-off when the original says so."""
        last = max((index for index, item in enumerate(items) if item.scored()), default=-1)
        trailing = items[last + 1 :]
        if not trailing:
            return items
        rows, columns = sheet_extent(sheet)
        words = [word.casefold() for word in resources.FOOTER_MARKERS]
        for cell in sheet.scan_non_empty(row_min=trailing[0].row, row_max=rows, col_min=1, col_max=columns):
            if any(word in " ".join(str(cell.value()).split()).casefold() for word in words):
                return items[: last + 1]
        if self.footer_seen(sheet, trailing[0].row) is True:
            return items[: last + 1]
        self.at(trailing[0], "严重度")
        raise unable(f"PFMEA“{sheet.title}”第{trailing[0].row}行起有未填S/O/D的行，原件单元格不能说明它们是表尾图例/履历还是缺少评分的失效项，需人工复核。")

    def footer_seen(self, sheet: Sheet, row: int) -> bool | None:
        """Look at a possible worksheet footer only when ordinary cell evidence does not resolve it."""
        from documents.excel.visual import ExcelRegionRenderError
        from openpyxl.utils.cell import get_column_letter

        from audit.checker_lib.visual import observe_excel_region

        if self.doc.path.suffix.lower() not in {".xlsx", ".xls", ".xlsm"} or self.scope.version_for_worksheet(sheet.ws) != self.doc.file_version_id:
            return None
        rows, cols = sheet_extent(sheet)
        if rows - row >= 20:
            return None
        values = (str(cell.value).strip() for line in sheet.ws.iter_rows(min_row=row, max_row=rows, max_col=cols) for cell in line if cell.value is not None)
        keywords = tuple(dict.fromkeys(value[:80] for value in values if value))[:16]
        if not keywords:
            return None
        fields = {
            "footer": "图中从第一行起直到末尾，都是表格之后的图例、符号说明、备注或签字区，不包含任何业务记录（如逐行填写的条目、评分或措施）。"
            "全部属于这类区域返回true；含有任何业务记录返回false；无法确定返回null。"
        }
        try:
            observed = observe_excel_region(self.target, sheet.ws, f"A{row}:{get_column_letter(cols)}{rows}", fields, keywords, cache={}, witness=self.facts.reads.record, whole_field=True)
        except (ExcelRegionRenderError, ValueError):
            return None
        value = observed.get("footer")
        return value if isinstance(value, bool) else None

    def project(self, sheets: list[Sheet]) -> str | None:
        """The one project the sheets state; unstated, placeholder or several projects leave it unknown."""
        found = {compact(value).upper() for sheet in sheets for value in labelled_values(sheet, _PROJECT_LABELS, rows=sheet_extent(sheet)[0], columns=sheet_extent(sheet)[1]) if compact(value)}
        return next(iter(found)) if len(found) == 1 and pair_identity(next(iter(found))) else None

    def require_readable(self, kinds: tuple[str, ...]) -> None:
        """A provided but unreadable original of the wanted type, or of an unknown type, may be the counterpart."""
        if self.batch and has_unavailable_counterpart(self.batch, kinds, customer="UAES"):
            raise UnavailableSourceError("当前批次有已提供但无法读取的关联资料，尚不能排除所需对端。")

    def untyped(self) -> list[AuditInput]:
        return unidentified_files(self.batch, self.target.audit_id)

    def lesson_citation(self, ctx: RuleContext) -> SearchHit | None:
        # The clause looks in the header, appendices, change history and revision notes; a failure item's
        # effect ("客户抱怨…") is analysis, not an input citation.
        vague: tuple[Sheet, int, int] | None = None
        for sheet in (Sheet(ctx, ws) for ws in (ctx.workbook.worksheets if ctx.workbook else ())):
            rows, columns = sheet_extent(sheet)
            body, _ = self.failure_area(sheet)
            for cell in sheet.scan_non_empty(row_min=1, row_max=rows, col_min=1, col_max=columns):
                if cell.row_index in body:
                    continue
                text = str(cell.value())
                if cited := self.lesson(text):
                    source = self.facts.cite(sheet, cell.row_index, cell.col_index)
                    return SearchHit((source,), f"PFMEA“{sheet.title}”第{cell.row_index}行引用经验教训：{cited}")
                if vague is None and self.vague(text):
                    vague = sheet, cell.row_index, cell.col_index
        if str(self.doc.path).lower().endswith(".pdf"):
            import fitz

            with fitz.open(str(self.doc.path)) as document:
                for page in document:
                    for block in self.outside_failure_table(page.get_text("blocks")):
                        if cited := self.lesson(block[4]):
                            source = self.facts.reads.record({"kind": "pdf_region", "page": page.number + 1, "bbox": list(block[:4])}, cited)
                            return SearchHit((source,), f"PFMEA第{page.number + 1}页引用经验教训：{cited}")
        # PDF coverage is verified on the original pages independently of table conversion.
        elif reason := self.unreadable():
            raise unable(f"{reason}，可读文字中没有经验教训引用，其余内容尚未读取，需人工复核。")
        if vague:
            sheet, row, col = vague
            self.cite(sheet, row, col)
            raise unable(f"“{sheet.title}”{ref(row, col)}只写了笼统的经验表述，无法确定所指的具体问题、批次或产品，需人工复核。")
        return None

    @cached_property
    def pdf_history(self) -> PdfHistory:
        """A signed revision is a local witness. Citation absence requires every page."""
        import fitz
        from documents.pdf.observations import native_form_text

        regions: list[EvidenceSource] = []
        complete = True
        revision = None
        headings: list[EvidenceSource] = []
        with fitz.open(self.doc.path) as document:
            for page in document:
                text = native_form_text(page)
                if text:
                    heading = next((line for line in text.splitlines() if re.search(r"(?:修改|更改|修订|变更)(?:履历|记录)|revisionhistory|changelog", _norm(line))), None)
                    if heading:
                        headings.append(evidence_source(self.doc.file_version_id, native_pdf_locator(page), heading.strip()))
                if text is None:
                    text = page.get_text()
                    view = survey.read_page(self.doc, page, _PAGE_HISTORY, PageHistoryLayout, magnify_figures=True) if text.strip() else None
                    if view and not revision and view[0].signed_revision and "signature" in view[0].illustrations and not any(g.role in {"unknown", "revision"} for g in view[0].unclear):
                        revision = self._signed_revision(page, view[0].signed_revision, view[1])
                    if not view or not self._history_layout(view[0], text):
                        complete = False
                        continue
                    regions.append(view[1])
                # Check the whole page, including text outside converted tables and citations split across blocks.
                # An unresolved citation anywhere precludes a complete negative search.
                joined = _norm(text)
                if any(_norm(word) in joined for word in _LESSONS) or self.vague(text):
                    complete = False
                # A cited corrective-action report may identify the case without a "lessons learned" heading.
                if any(re.search(r"(?<![a-z0-9])8D(?![a-z0-9])", block[4], re.I) for block in self.outside_failure_table(page.get_text("blocks"))):
                    complete = False
                regions.append(evidence_source(self.doc.file_version_id, native_pdf_locator(page, page.rect), ""))
        self.facts.reads.include(regions)
        return PdfHistory(tuple(regions) if complete else (), revision, tuple(headings))

    def _signed_revision(self, page, box: NormalizedBox, frame: EvidenceSource) -> SearchHit | None:
        """A merged signature cell binds only one populated, aligned revision row."""
        import fitz

        if page.rotation:
            return None
        region = fitz.Rect(*(v * scale / 1000 for v, scale in zip(box, (page.rect.width, page.rect.height) * 2, strict=True)))
        images = [fitz.Rect(im["bbox"]) for im in page.get_image_info()]
        matches = [image for image in images if region.intersects(image)]
        if len(matches) != 1 or not matches[0].contains((region.tl + region.br) / 2):
            return None
        (image,) = matches
        names = {name: tuple(map(_norm, aliases)) for name, aliases in resources.REVISION_FIELDS.items()}
        for table in page.find_tables().tables:
            data = table.extract()
            cells = {(i, j): value for i, row in enumerate(data) for j, value in enumerate(row) if value}
            for h, roles in header_roles(cells, names, normalize=_norm):
                fields = {role: col for col, labels in roles.items() for role in labels}
                if fields.keys() != names.keys() or len(roles) != len(names) or any(len(labels) != 1 for labels in roles.values()):
                    continue
                headers = table.rows[h].cells
                title = headers[fields.pop("修改人")]
                slots = [cell for cell in table.cells if cell[::2] == title[::2] and (cell[3] == title[1] or cell[1] == title[3]) and fitz.Rect(cell).contains(image)]
                if len(slots) != 1:
                    continue
                (slot,) = slots
                rows = [(i, row.cells) for i, row in enumerate(table.rows) if any((cell := row.cells[j]) and slot[1] <= cell[1] < slot[3] and data[i][j] for j in fields.values())]
                if len(rows) != 1:
                    continue
                ((i, row_cells),) = rows
                values = {name: data[i][j] for name, j in fields.items()}
                if not all(map(substantive, values.values())) or not _DATE.fullmatch(values["日期"]):
                    continue
                if any(row_cells[j][::2] != headers[j][::2] or row_cells[j][3] > slot[3] or any(im.intersects(row_cells[j]) for im in images) for j in fields.values()):
                    continue
                if len({row_cells[j][1::2] for j in fields.values()}) != 1:
                    continue
                sources = [self.facts.reads.record(native_pdf_locator(page, row_cells[j]), data[i][j]) for j in fields.values()]
                signature = self.facts.reads.record(native_pdf_locator(page, image), "修改人栏签名", visual=True)
                return SearchHit((*sources, signature, frame), f"第{page.number + 1}页修改记录：{values['版本']}，{values['日期']}，{values['内容']}，修改人栏已签字。")
        return None

    @staticmethod
    def _history_layout(layout: HistoryLayout, text: str) -> bool:
        if layout.case_notes or layout.unclear or "other" in layout.illustrations:
            return False
        # Decorative clipping is irrelevant only when the native title itself corroborates it.
        for title in layout.clipped_headings:
            fragment = _norm(title.visible_text)
            role = r"公司|company|co\.?[,]?ltd" if title.role == "company" else r"失效模式|pfmea|processfailuremode"
            if len(fragment) < 2 or not any(fragment in _norm(line) and re.search(role, _norm(line)) for line in text.splitlines()):
                return False
        return survey.has_anchor(layout.anchor, text)

    def history_views(self, sheet: Sheet, spans: tuple[tuple[int, int], ...], excluded: tuple[range, frozenset[int]]) -> tuple[EvidenceSource, ...]:
        """Reconcile the printed header and appendices with the same original cells."""
        if not survey.enabled(HistoryLayout) or sheet.ws.sheet_state != "visible":
            return ()
        reader = native_text_table(self.doc, sheet.title)
        if not reader:
            return ()
        width = reader.table["cols"]
        drawings = drawing_rows(self.doc, sheet.title, sheet.ws.max_row, width, excluded=excluded)
        if drawings is None:
            return ()
        # A graphic beside the analysis columns can belong to a note or a revision.
        extra = sorted((top, bottom) for top, bottom in drawings if not any(a <= top <= bottom <= b for a, b in spans))
        labels = [d for d in placed_drawings(str(self.doc.path), sheet.title) if d.text.strip()]
        views = []
        for first, last in (*spans, *extra):
            if first > last:
                continue
            if not readable_text(self.doc, sheet.title, first, last):
                return ()
            lines = [str(c.value()) for c in sheet.scan_non_empty(row_min=first, row_max=last, col_min=1, col_max=width)]
            for label in labels:
                if label.place is None:
                    return ()
                if first <= label.place[0] and label.place[2] <= last:
                    if self.lesson(label.text) or self.vague(label.text):
                        return ()
                    lines.append(label.text)
            text = "\n".join(lines)
            if not text or re.search(r"(?<![a-z0-9])8D(?![a-z0-9])", text, re.I):
                return ()
            area = f"A{first}:{ref(last, width)}"
            view = survey.read_sheet(self.doc, sheet.title, area, _HISTORY_LAYOUT, HistoryLayout)
            if not view or not self._history_layout(view[0], text):
                return ()
            views.append(view[1])
        self.facts.reads.include(tuple(views))
        return tuple(views)

    @staticmethod
    def failure_area(sheet: Sheet) -> tuple[range, frozenset[int]]:
        """The failure table's header through its last scored row, and its identified columns."""
        if not any(candidate.ws is sheet.ws for candidate in Table(sheet.ctx).find_sheets("PFMEA")):
            return range(0), frozenset()
        try:
            section = sheet.section("PFMEA失效区")
        except ReadAbort:
            return range(0), frozenset()
        columns = section.columns(optional=tuple(spec.canonical_name for spec in resources.DOCUMENT[2]))
        header = section.resolved.header_row
        scored = [row.row_index for row in section.rows_from(columns) if any(meaningful(row.value(name)) for name in _SCORES if name in columns)]
        return range(header, max(scored, default=header) + 1), frozenset(column.header_col for column in columns.values())

    @staticmethod
    def outside_failure_table(blocks: list) -> list:
        """Text blocks of a PDF page above its S/O/D header row or from its revision/legend footer on."""
        header = min((block[1] for block in blocks if any(name in block[4] for name in _SCORES)), default=None)
        if header is None:
            return blocks
        words = [word.casefold() for word in resources.FOOTER_MARKERS]
        footer = min((block[1] for block in blocks if block[1] > header and any(word in " ".join(block[4].split()).casefold() for word in words)), default=float("inf"))
        return [block for block in blocks if block[3] <= header or block[1] >= footer]

    def unread_graphic(self, sheet: Sheet, failure_area: tuple[range, frozenset[int]] | None = None) -> str:
        """Find a drawing that could contain a citation or revision, including image-only appendices."""
        if self.doc.path.suffix.lower() not in {".xlsx", ".xlsm"} or (reader := native_text_table(self.doc, sheet.title)) is None:
            return f"“{sheet.title}”的图层范围未读清"
        visuals = reader.table.get("visual_evidence", ())
        body, body_columns = failure_area or (range(0), frozenset())
        # Prefer a placed image when identifying an unread region for a reviewer.
        for visual in sorted(visuals, key=lambda item: not item.get("references")):
            region = visual_region(visual)
            if region is None:
                return f"“{sheet.title}”有未定位图形"
            top, left, bottom, right = region
            if body.start < top <= bottom < body.stop and all(col in body_columns for col in range(left, right + 1)):
                continue
            return f"有嵌入图片或图形未核对，如“{sheet.title}”{ref(top, left)}:{ref(bottom, right)}"
        return ""

    @staticmethod
    def score(item: Item, name: str) -> Decimal | None:
        try:
            value = Decimal(item.values[name])
        except (InvalidOperation, ValueError):
            return None
        return value if value.is_finite() else None

    @staticmethod
    def raw(sheet: Sheet, row: int, column: int) -> Any:
        merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, column) if sheet.ctx.ops is not None else None
        if isinstance(sheet, ScanSheet) and merged and merged.min_col != merged.max_col:
            return UNREADABLE  # One image spanning independent fields cannot establish either one.
        anchor = (merged.min_row, merged.min_col) if merged else (row, column)
        return sheet.ws.cell(*anchor).value

    def agreed_absence(self, sheet: Sheet, row: int, column: int) -> tuple[EvidenceSource, ...]:
        """Both reads can establish absence without establishing an exact transcription."""
        if not isinstance(sheet, ScanSheet):
            return ()
        span = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, column)
        if span and span.min_col != span.max_col:
            return ()
        anchor = (span.min_row if span else row, column)
        pair = sheet.alternatives.get(anchor)
        location = sheet.sites.get(anchor)
        if not location or not pair or not all(_ABSENCE.fullmatch(_norm(text)) for text in pair):
            return ()
        return tuple(self.facts.reads.record(location, text, visual=True) for text in pair)

    @staticmethod
    def score_slot(sheet: Sheet, row: int, column: int) -> bool:
        """A missing divider leaves the role unresolved even if both reads also lacked text."""
        if not isinstance(sheet, ScanSheet):
            return True
        merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, column)
        if merged:
            return merged.min_col == merged.max_col
        return (row, column) in sheet.sites

    @staticmethod
    def anchored_here(sheet: Sheet, row: int, column: int) -> bool:
        merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, column) if sheet.ctx.ops is not None else None
        return merged is None or merged.min_row == row

    def header_columns(self, sheet: Sheet) -> dict[str, int]:
        """Step-6 and risk columns found by their labels in the table header band (header row and the two rows below)."""
        section = self.section(sheet, "PFMEA失效区")
        header = section.resolved.header_row
        rows, columns = sheet_extent(sheet)
        labels: dict[int, str] = {}
        for row in range(max(1, header - 1), min(rows, header + 2) + 1):
            for column in range(1, columns + 1):
                value = sheet.ws.cell(row, column).value
                if value is not None and str(value).strip():
                    labels.setdefault(column, "")
                    labels[column] += " " + _norm(value)
        found: dict[str, int] = {}
        taken = next((column for column, text in sorted(labels.items()) if "采取的措施" in text or re.search(r"actionstaken|actiontaken", text)), None)
        for column, text in sorted(labels.items()):
            after = taken is not None and column > taken
            if "rpn" in text.replace("\n", "") or "风险优先数" in text or re.search(r"r\s*p\s*n", text):
                found.setdefault("RPN'" if after else "RPN", column)
            if re.fullmatch(r"\s*ap\s*", text) or "行动优先级" in text or "actionpriority" in text:
                found.setdefault("AP'" if after else "AP", column)
            if "建议措施" in text or "recommend" in text:
                found.setdefault("建议措施", column)
            if "责任" in text or "responsib" in text:
                found.setdefault("责任人", column)
            if "目标完成日期" in text or "完成日期" in text or "targetcompletion" in text or "targetdate" in text:
                found.setdefault("目标日期", column)
            if after:
                if re.search(r"(^|\s)s($|\s)|严重度|sev", text):
                    found.setdefault("S'", column)
                elif re.search(r"(^|\s)o($|\s)|频度|occ", text):
                    found.setdefault("O'", column)
                elif re.search(r"(^|\s)d($|\s)|探测度|det", text):
                    found.setdefault("D'", column)
        if taken is not None:
            found["采取的措施"] = taken
        return found

    def step_column(self, sheet: Sheet) -> int | None:
        section = self.section(sheet, "PFMEA失效区")
        header = section.resolved.header_row
        _rows, columns = sheet_extent(sheet)
        for column in range(1, columns + 1):
            for row in range(max(1, header - 1), header + 3):
                text = _norm(sheet.ws.cell(row, column).value)
                if any(word in text for word in ("工序号", "过程编号", "processno", "工序编号", "op号", "步骤号")):
                    return column
        function = section.columns(optional=tuple(spec.canonical_name for spec in resources.DOCUMENT[2])).get("功能")
        if function is None or function.header_col < 2:
            return None
        left = function.header_col - 1
        rows, _ = sheet_extent(sheet)
        values = [str(sheet.ws.cell(row, left).value).strip() for row in range(header + 1, rows + 1) if sheet.ws.cell(row, left).value not in (None, "")]
        numeric = [value for value in values if _STEP.fullmatch(value)]
        return left if numeric and len(numeric) >= len(values) / 2 else None

    _GENERIC = ("参考以往经验", "以往经验", "参考经验", "历史经验", "首次发行", "无", "/", "n/a", "na", "见附件", "见附表")

    @staticmethod
    def lesson(text: str) -> str | None:
        folded = text.casefold()
        for term in _LESSONS:
            if term not in folded or any(word in text for word in _TEMPLATE_WORDS):
                continue
            # A bilingual label ("经验教训 Lessons Learned") is not a citation: what follows must name something.
            rest = folded.split(term, 1)[1]
            for other in _LESSONS:
                rest = rest.replace(other, "")
            if len(re.sub(r"[\W_]", "", rest)) >= 4:
                break
        else:
            return None
        folded = _norm(text)
        for term in _LESSONS:
            folded = folded.replace(_norm(term), "")
        for word in Rows._GENERIC:
            folded = folded.replace(_norm(word), "")
        return " ".join(text.split())[:200] if len(re.sub(r"[\W_]", "", folded)) >= 4 else None

    @staticmethod
    def vague(text: str) -> bool:
        """A lessons-learned mention that only says "参考以往经验" or the like, naming no problem, batch or product."""
        folded = _norm(text)
        if not any(term in folded for term in ("经验教训", "lessonslearned", "以往经验", "历史问题", "客户抱怨", "过往失效", "类似产品")):
            return False
        return Rows.lesson(text) is None and any(_norm(word) in folded for word in ("参考以往经验", "以往经验", "参考经验", "历史经验", "类似产品"))

    def revision_rows(self, ctx: RuleContext) -> Iterator[tuple[Sheet, int, Mapping[str, int], Mapping[str, Any]]]:
        """Read a revision block on either side of its labels. An adjacent failure table ends that block."""
        keys = {name: tuple(map(_norm, words)) for name, words in resources.REVISION_FIELDS.items()}
        for sheet in (Sheet(ctx, ws) for ws in (ctx.workbook.worksheets if ctx.workbook else ())):
            rows, columns = sheet_extent(sheet)
            cells = {(row, column): text for row in range(1, rows + 1) for column in range(1, columns + 1) if (text := _norm(sheet.ws.cell(row, column).value)) and len(text) <= 40}
            headers = dict(header_rows(cells, keys, require=keys.keys(), normalize=_norm))
            if not headers:
                continue
            failure_rows, failure_columns = self.failure_area(sheet)
            for row, found in headers.items():
                overlaps = not failure_columns.isdisjoint(found.values())
                below = range(row + 1, rows + 1)
                above = range(row - 1, 0, -1)
                for direction in (below, above):
                    for line in direction:
                        if line in headers or (overlaps and line in failure_rows):
                            break
                        values = {name: self.raw(sheet, line, column) for name, column in found.items()}
                        if not any(meaningful(value) for value in values.values()):
                            break
                        yield sheet, line, found, values

    @staticmethod
    def integer(value: Any) -> int | None:
        try:
            number = Decimal(str(value).strip())
        except Exception:
            return None
        if not number.is_finite() or number != number.to_integral_value():
            return None
        return int(number)

    def pfmea_characteristics(self, items: list[Item]) -> list[tuple[Item, set[str], set[str]]]:
        """(item, names, tolerances): the names a row gives in 功能/要求 and the specifications it writes."""
        out = []
        for item in items:
            names = {characteristic_name(item.values.get(key, "")) for key in ("功能", "要求")} - {""}
            tolerances = {tolerance(item.values.get(key, "")) for key in ("失效模式", "要求", "功能")} - {""}
            out.append((item, names, tolerances))
        return out

    @cached_property
    def _dimensions(self) -> dict[bytes, DrawnDimension]:
        return {}

    def drawn_dimension(self, page: Any, bbox: Any, version: str) -> tuple[str | None, str | None]:
        """Pixels include overlays at this placement. A reused PDF image object need not show the same measurement."""
        import fitz

        page_number = page.number + 1
        area = (fitz.Rect(bbox) + (-2, -2, 2, 2)) & page.rect
        fact = read_dimension(page, area, self._dimensions)
        text, name = dimension_text(fact), fact.name
        locator = {"kind": "pdf_region", "page": page_number, "bbox": [area.x0, area.y0, area.x1, area.y1], "engine": "ocr_llm", "fact": "drawn_dimension"}
        self.facts.reads.record(locator, " ".join(v for v in (name, text) if v) or "未能辨认", version, visual=True)
        return text, name

    def drawn_list_rows(self, item: Any) -> list[tuple[str, str, str, str, Any]]:
        """(where, literal name, dimension, mark, None) for each mark of a PDF list whose characteristic is a picture.

        A mark is a short code under a “特殊特性符号” heading; its characteristic is the picture just left of it on the
        same line. A picture that cannot be read keeps an empty dimension, which stays open for a person."""
        import fitz

        path = str(item.file_url)
        version = str((getattr(item, "file_metadata", None) or {}).get("file_version_id") or item.audit_id)
        found = []
        with fitz.open(path) as document:
            for page in document:
                blocks = page.get_text("blocks")
                heads = [(block[0] - 15, block[2] + 15) for block in blocks if "特殊特性符号" in "".join(block[4].split())]
                pictures = page.get_image_info()
                grid = {tuple(cell) for table in page.find_tables().tables for row in table.rows for cell in row.cells if cell}
                for block in blocks:
                    text = " ".join(block[4].split())
                    middle_x, middle_y = (block[0] + block[2]) / 2, (block[1] + block[3]) / 2
                    if not text or len(text) > 12 or block[1] < 0 or not any(left <= middle_x <= right for left, right in heads):
                        continue
                    if not mark_tokens(text) or unknown_marks(text) or not re.search(r"[a-z★]|sc|cc", _norm(text)):
                        continue
                    beside = [
                        picture
                        for picture in pictures
                        if picture["bbox"][2] <= block[0] + 1 and block[0] - picture["bbox"][2] < 120 and abs((picture["bbox"][1] + picture["bbox"][3]) / 2 - middle_y) <= 8
                    ]
                    if beside:
                        picture = max(beside, key=lambda entry: entry["bbox"][2])
                        shape = fitz.Rect(picture["bbox"])
                        # A caption is evidence only in this picture's own table cell.
                        cells = [fitz.Rect(c) for c in grid if fitz.Rect(c).contains(shape)]
                        native = None
                        if len(cells) == 1 and sum(cells[0].contains(fitz.Rect(p["bbox"])) for p in pictures) == 1:
                            native = page.get_textbox(cells[0]).strip()
                        found.append((page.number + 1, middle_y, text, tuple(shape), native))
            label = f"特殊特性清单“{original_name(item)}”"
            rows = []
            found.sort(key=lambda entry: (entry[0], entry[1]))
            for index, (page_number, _middle_y, mark, bbox, native) in enumerate(found):
                dimension, image_name = self.drawn_dimension(document[page_number - 1], bbox, version)
                name = native or image_name or ("" if native == image_name == "" else None)
                order = sum(1 for entry in found[: index + 1] if entry[0] == page_number)
                rows.append((f"{label}第{page_number}页自上而下第{order}个图片特性（符号“{mark}”）", name, dimension, mark, None))
        return rows  # type: ignore[return-value]

    def item_dimensions(self, items: list[Item]) -> dict[int, list[tuple[str | None, str | None]]] | None:
        """id(item) -> the dimensions pictured in its failure mode cell, for a PDF PFMEA; None when cells cannot be placed."""
        import fitz

        path = str(self.doc.path)
        if not path.lower().endswith(".pdf") or not items:
            return {}
        first = next((item for item in items if "失效模式" in item.columns), None)
        if first is None or self.drawn(first.sheet, first.row, first.columns["失效模式"]) is None:
            return None
        version = str((getattr(self.target, "file_metadata", None) or {}).get("file_version_id") or self.target.audit_id)
        with fitz.open(path) as document:
            pictures = {page.number + 1: page.get_image_info() for page in document}
            out: dict[int, list[tuple[str | None, str | None]]] = {}
            for item in items:
                column = item.columns.get("失效模式")
                if column is None:
                    continue
                merged = item.sheet.ctx.ops.get_detailed_merge_info(item.sheet.ws, item.row, column)
                anchor = (merged.min_row, merged.min_col) if merged else (item.row, column)
                place = self.page_region(item.sheet, *anchor)
                if place is None:
                    continue
                page_number, box = place
                cell = fitz.Rect(box)
                for picture in pictures.get(page_number, []):
                    shape = fitz.Rect(picture["bbox"])
                    if abs(shape & cell) >= 0.5 * abs(shape) > 0:
                        out.setdefault(id(item), []).append(self.drawn_dimension(document[page_number - 1], shape, version))
        return out

    def with_drawn_rows(self, characteristics: list[Characteristic]) -> tuple[list[Characteristic], list]:
        """(text rows, pictured rows): a PDF list whose marked rows came back without name and value is read again from its page."""
        drawn: list[tuple[str, str, str, str, Any]] = []
        kept = list(characteristics)
        for item in {entry.audit_id: entry for kind in _LISTS for entry in self.batch_files(kind)}.values():
            if not str(item.file_url).lower().endswith(".pdf"):
                continue
            label = f"特殊特性清单“{original_name(item)}”"
            blank = [row for row in kept if row.label == label and not row.name and not row.spec]
            if not blank:
                continue
            pictured = self.drawn_list_rows(item)
            if pictured:
                # Conversion can collapse multiple original rows. Keep unaccounted-for rows open rather than deleting them.
                if [row.mark for row in blank] == [row[3] for row in pictured]:
                    kept = [row for row in kept if row not in blank]
                drawn.extend(pictured)
        return kept, drawn

    def pfd_operations(self, ctx: RuleContext, pfds: list[AuditInput]) -> tuple[list[tuple[str, str, str, str]], list[str], list[Exception]]:
        """(step, description, file, product characteristic) of every same-round PFD operation, and the PFDs not read.

        A flow chart table has a step column and an operation description column with the activity symbol lanes
        between them; a lane headed 搬运/运输 holds the transport activity."""
        from fitz import FileDataError

        operations, unread, errors = [], [], []
        for item in pfds:
            name = original_name(item)
            if str(item.file_url).lower().endswith(".pdf"):
                try:
                    rows, gaps = self.pdf_flow_rows(item)
                except (FormInputError, FileDataError) as exc:
                    errors.append(exc)
                    continue
                operations.extend(rows)
                unread.extend(gaps)
                continue
            with self.reading(item, flowchart.PDF_SPECS, ("过程流程图",)):
                sheets = Table(ctx).find_sheets("过程流程图")
                if not sheets:
                    unread.append(f"{name}（未定位工序表）")
                if gap := self.facts.coverage_gap(item):
                    unread.append(f"{name}（{gap}）")
                for sheet in sheets:
                    try:
                        section = sheet.section("流程区")
                    except ReadAbort:
                        unread.append(f"{name}（未能定位工序号与过程描述表头）")
                        continue
                    header = section.resolved.header_row
                    step_column, text_column = section.column("工序号").header_col, section.column("过程描述").header_col
                    _rows, last = sheet_extent(sheet)
                    product = next((column for column in range(text_column + 1, last + 1) if re.search(r"产品特性|productcharacteristic", _norm(self.raw(sheet, header, column)))), None)
                    for row in section.rows("工序号", "过程描述"):
                        step = "" if self.raw(sheet, row.row_index, step_column) is None else str(self.raw(sheet, row.row_index, step_column)).strip()
                        description = " ".join(str(row.value("过程描述") or "").split())
                        if not description or not self.anchored_here(sheet, row.row_index, text_column):
                            continue
                        if step and not step_ids(step):
                            unread.append(f"{name}／{sheet.title}第{row.row_index}行“{description}”的工序号“{step}”未读清")
                            continue
                        characteristic = "" if product is None else " ".join(str(self.raw(sheet, row.row_index, product) or "").split())
                        step_site = self.facts.cite(sheet, row.row_index, step_column)
                        source = self.facts.cite(sheet, row.row_index, text_column)
                        operations.append((Place.at(step, step_site), Place.at(description, source), f"{name}／{sheet.title}", characteristic))
        return operations, unread, errors

    def pdf_flow_rows(self, item):
        """Read independently located native tables, with one coverage report per unaccounted table/row."""
        import fitz

        rows, unread = [], []
        name = original_name(item)
        version = version_of(item)
        try:
            content = Path(item.file_url).read_bytes()
        except OSError as exc:
            raise FormInputError("cannot_read_related_original") from exc
        aliases = (("步骤", "工序号", "工序编号", "step"), ("过程描述", "工序描述", "processdescription", "operationdescription"), ("产品特性", "productcharacteristic"))
        with fitz.open(stream=content, filetype="pdf") as document:
            for page in document:
                where = f"{name}第{page.number + 1}页"
                relevant = False
                for n, table in enumerate(page.find_tables().tables if page.get_text().strip() else (), 1):
                    loc = f"{where}表{n}"
                    indices = None
                    candidate, body_seen = False, False
                    for row_number, (row, line) in enumerate(zip(table.extract(), table.rows, strict=True), 1):
                        values = [str(value).strip() if value is not None else "" for value in row]
                        folded = [_norm(value) for value in values]
                        headers = [[i for i, value in enumerate(folded) if any(alias in value for alias in words)] for words in aliases]
                        if len(headers[0]) == len(headers[1]) == 1 and headers[0][0] != headers[1][0]:
                            a, b = headers[0][0], headers[1][0]
                            c = headers[2][0] if len(headers[2]) == 1 and headers[2][0] not in {a, b} else None
                            indices = a, b, c
                            candidate = relevant = True
                            continue
                        if indices is None:
                            candidate |= bool(headers[0] or headers[1]) or bool(values and step_ids(values[0]) and any(values[1:]))
                            continue
                        a, b, c = indices
                        step, desc = values[a], values[b]
                        if not (step or desc):
                            continue
                        # The notes or sign-off rows follow the last operation; what comes after them (a revision table) is not one.
                        if any(marker in _norm(step) for marker in map(_norm, flowchart.STOP_MARKERS)):
                            break
                        body_seen = True
                        row_loc = f"{loc}第{row_number}行"
                        if not (step_ids(step) and desc and line.cells[a] and line.cells[b]):
                            unread.append(f"{row_loc}未定位明确的工序号或过程描述")
                            continue
                        obj = values[c] if c is not None else ""
                        # Cite each bound operand in the native page, rather than a converted cell position.
                        observed = [(a, step), (b, desc)]
                        if c is not None and obj and line.cells[c]:
                            observed.append((c, obj))
                        for column, text in observed:
                            source = evidence_source(version, {**native_pdf_locator(page, line.cells[column]), "engine": "native", "fact": "flow_step"}, text)
                            self.facts.reads.include((source,))
                            if column == b:
                                desc = Place.at(desc, source)
                            elif column == a:
                                step = Place.at(step, source)
                        rows.append((step, desc, row_loc, obj))
                    if candidate:
                        relevant = True
                        if indices is None or not body_seen:
                            unread.append(f"{loc}疑似工序表，但未能绑定工序号、过程描述与数据行")
                if not relevant:
                    unread.append(f"{where}未定位到工序表原文")
        return rows, unread

    def pdf_step_items(self):
        """Native table cells keep the step number, full operation and a failure mode on the same physical row."""
        import fitz

        rows = {}
        unread = []
        with fitz.open(str(self.doc.path)) as document:
            for page in document:
                page.set_rotation(0)
                found = False
                for table in page.find_tables().tables if page.get_text().strip() else ():
                    cells = table.extract()
                    if not cells:
                        continue
                    header = [_norm(c) for c in cells[0]]
                    keys = {}
                    for field, words in (("工序号", ("工序号", "过程编号", "processno")), ("功能", ("项目/功能", "item/function", "工序/功能")), ("失效模式", ("失效模式", "failuremode"))):
                        cols = [i for i, c in enumerate(header) if any(word in c for word in words)]
                        if len(cols) == 1:
                            keys[field] = cols[0]
                    if len(keys) != 3:
                        continue
                    for row_number, boxes in enumerate(table.rows[1:], 2):
                        fields = {field: boxes.cells[col] for field, col in keys.items()}
                        if not all(fields.values()):
                            continue
                        values = {field: page.get_text(clip=fitz.Rect(box)).strip() for field, box in fields.items()}
                        identifiers = step_ids(values["工序号"])
                        if not identifiers or not values["功能"] or not substantive(values["失效模式"]):
                            continue
                        sources = {field: evidence_source(self.doc.file_version_id, native_pdf_locator(page, box), values[field]) for field, box in fields.items()}
                        item = PdfStepItem(page.number + 1, row_number, values, sources)
                        found = True
                        for step_id in identifiers:
                            rows.setdefault(step_id, []).append(item)
                if not found:
                    unread.append(page.number + 1)
        return rows, unread

    _section = _BASE.sections["特殊特性区"]

    EXTRA_RESOURCE = replace(
        _BASE,
        columns={
            **_BASE.columns,
            "零件": _BASE.columns["零件"].model_copy(update={"aliases": (*_BASE.columns["零件"].aliases, *special_list.PART_NUMBER, "Part Number", "Part No.")}),
            "要求": _BASE.columns["要求"].model_copy(update={"aliases": (*_BASE.columns["要求"].aliases, "要求", "Requirement")}),
            **{field.canonical_name: field for field in (*_LIST_FIELDS, _FMEA_OPERATION)},
        },
        sections={
            **_BASE.sections,
            "特殊特性区": _section.model_copy(
                update={
                    "header_anchors": (*_section.header_anchors, "过程特性名称", "过程特性值", "过程特性类别"),
                    "row_anchors": (*_section.row_anchors, "过程特性名称", "过程特性值"),
                }
            ),
        },
    )

    def recorded_operation(self, item: Item) -> tuple[str, int | None]:
        """The optional operation-name cell. The caller selects whether it is a witness."""
        if (sheet := getattr(item, "sheet", None)) is None:
            return "", None
        columns = self.__dict__.setdefault("_operation_columns", {})
        if id(sheet.ws) not in columns:
            field = self.section(sheet, "PFMEA失效区").columns(optional=("分析工序",)).get("分析工序")
            columns[id(sheet.ws)] = field.header_col if field else None
        column = columns[id(sheet.ws)]
        return (str(self.raw(sheet, item.row, column) or "").strip(), column) if column else ("", None)

    def header_parts(self, sheet, stop, *, sites=None):
        """Only a part-number field above the actual table, never unrelated codes or values in other files."""
        _, cols = sheet_extent(sheet)
        parts = set()
        for cell in sheet.scan_non_empty(row_min=1, row_max=stop, col_min=1, col_max=cols):
            label, *inline = re.split("[:：]", str(cell.value()), maxsplit=1)
            if _field_key(label) not in _PART_FIELDS:
                continue
            row, col = cell.row_index, cell.col_index
            if inline and inline[0].strip():
                value = inline[0]
                # A converted page line can join several "label：value" fields in one cell
                # ("产品件号 Part No.： <编号> <名称> 图号 Drawing No.： ..."). Take the value only when
                # it is one whole token followed by nothing but the next field's heading.
                if re.search(r"[:：]", value):
                    head = re.split(r"[:：]", value, maxsplit=1)[0].split()
                    value = head[0] if len(head) > 1 and _field_heading(" ".join(head[1:])) else value
            else:
                merge = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, col)
                right = (merge.max_col if merge else col) + 1
                value = self.raw(sheet, row, right) if right <= cols else None
                if _field_heading(str(value or "").strip()):
                    # Adjacent headings form a header row; their respective values are below, not each other.
                    row = (merge.max_row if merge else row) + 1
                    value = self.raw(sheet, row, col) if row <= stop and _number_field(self.raw(sheet, row, right)) else None
                else:
                    col = right
            if number := _number_field(value):
                source = self.facts.cite(sheet, row, col)
                if sites is not None:
                    sites.append((number, source))
                parts.add(number)
        return parts

    def _positional_parts(self, sheet, stop, *, sites=None):
        """A header value standing in the part-number place whose label cell is left blank (product owner, 2026-11-24):
        a whole code of letters and digits whose cell to the left is empty. Labelled values (an FMEA number, a date)
        and bare numbers are not it. With ``sites``, (number, source) is added to it."""
        _, cols = sheet_extent(sheet)
        found = {}
        for cell in sheet.scan_non_empty(row_min=1, row_max=stop, col_min=2, col_max=cols):
            value = str(cell.value() or "").strip()
            if not re.fullmatch(r"(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9]+", value):
                continue
            row, col = cell.row_index, cell.col_index
            merge = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, col)
            left = (merge.min_col if merge else col) - 1
            if str(self.raw(sheet, row, left) or "").strip():
                continue
            found[value] = (row, col)
        if len(found) == 1:
            value, (row, col) = next(iter(found.items()))
            self.cite(sheet, row, col)
            if sites is not None:
                sites.append((value, self.facts.cite(sheet, row, col)))
            return {value}
        return set()

    def part_sites(self, ctx) -> list[tuple[str, Any]]:
        """``part_number``'s reading with where it is written, [(number, source)]: what another document says this
        PFMEA writes. Empty unless it reads one number."""
        stops = [(sheet, self.section(sheet, "PFMEA失效区").resolved.header_row - 1) for sheet in self.sheets(ctx)]
        sites: list[tuple[str, Any]] = []
        found = set().union(*(self.header_parts(sheet, stop, sites=sites) for sheet, stop in stops))
        if not found:
            found = set().union(*(self._positional_parts(sheet, stop, sites=sites) for sheet, stop in stops))
        return sites if len(found) == 1 else []

    def part_number(self, ctx):
        if sites := self.part_sites(ctx):
            return sites[0][0], ""
        return None, "PFMEA表头未取得唯一、明确标为零件号或物料编号的原值，也没有唯一一个处在零件号位置、标签留空的编号"

    def scoped_rows(self, ctx, part, project):
        classified, unresolved, legends = [], [], {}
        lists = {item.audit_id: item for kind in _LISTS for item in self.batch_files(kind)}
        for item in lists.values():
            label = f"特殊特性清单“{original_name(item)}”"
            with self.reading(item, special_list.PDF_SPECS, ("特殊特性清单",)):
                if gap := self.facts.coverage_gap(item):
                    unresolved.append(f"{label}（{gap}）")
                sheets = Table(ctx).find_sheets("特殊特性清单")
                if not sheets:
                    unresolved.append(f"{label}的清单表格未能完整读取")
                for sheet in sheets:
                    section = self.section(sheet, "特殊特性区")
                    columns = section.columns(optional=("零件", "特性名称", "过程特性名称", "特性值", "特性类别", *(field.canonical_name for field in _LIST_FIELDS)))
                    header = section.resolved.header_row
                    part_heading = _field_key(self.raw(sheet, header, columns["零件"].header_col)) if "零件" in columns else ""
                    if part_heading not in _PART_ROWS:
                        columns = {k: v for k, v in columns.items() if k != "零件"}
                    stated = self.header_parts(sheet, header - 1)
                    if "零件" not in columns and len(stated) != 1:
                        unresolved.append(f"{label}未能从表头确认唯一物料编号，也没有逐行的物料栏")
                        continue
                    theirs = self.project([sheet])
                    if other_project([project], [theirs]):
                        continue
                    matched, rows = False, []
                    for row in section.rows_from(columns):
                        # Only a row-bearing identity, or one genuinely single-material sheet
                        # whose identity is stated in its header, can own a characteristic.
                        owner_site = None
                        if "零件" in columns:
                            owner = self.raw(sheet, row.row_index, columns["零件"].header_col)
                            ids = labelled_number(owner)
                            if not ids and part_heading not in _PART_FIELDS:
                                ids = parts_in(owner)
                            if not pair_identity(owner) or len(ids) != 1:
                                unresolved.append(f"{label}第{row.row_index}行未能确认所属物料")
                                continue
                            same = ids == {part}
                            if same:
                                owner_site = self.facts.cite(sheet, row.row_index, columns["零件"].header_col)
                        else:
                            same = stated == {part}
                        if not same:
                            continue
                        matched = True
                        operation = str(row.value("清单工序") or "").strip() if "清单工序" in columns else ""
                        for keys in (("特性名称", "特性值", "特性类别"), ("过程特性名称", "过程特性值", "过程特性类别")):
                            name_key, spec_key, mark_key = keys
                            if name_key not in columns:
                                continue
                            name = str(row.value(name_key) or "").strip()
                            spec = str(row.value(spec_key) or "").strip() if spec_key in columns else ""
                            mark = str(self.raw(sheet, row.row_index, columns[mark_key].header_col) or "").strip() if mark_key in columns else ""
                            if not (name or spec or mark):
                                continue
                            # Text headed as a process characteristic, but actually carrying only a
                            # quoted instruction reference, needs review, not a fabricated name/spec pair.
                            if mark_key not in columns and not spec:
                                if name_key == "过程特性名称":
                                    unresolved.append(f"{label}第{row.row_index}行过程特性没有可定位的规格/符号")
                                continue
                            cell = sheet, row.row_index, columns[name_key].header_col
                            name = Place.of(name, *cell)
                            if spec_key in columns:
                                spec = Place.of(spec, sheet, row.row_index, columns[spec_key].header_col)
                            if mark_key in columns:
                                mark = Place.of(mark, sheet, row.row_index, columns[mark_key].header_col)
                            rows.append(Characteristic(label, row.row_index, name, spec, mark, "process" if name_key == "过程特性名称" else "product", operation, owner_site))
                    if not matched:
                        continue
                    # Same batch means same project; only two projects both written and different part them.
                    if not rows:
                        unresolved.append(f"{label}已确认同项目同物料，但未能读取该物料的特性行")
                    else:
                        definitions: dict[str, frozenset[str]] = {}
                        last, right = sheet_extent(sheet)
                        for cell in sheet.scan_non_empty(row_min=1, row_max=last, col_min=1, col_max=right):
                            if definition := local_classes(str(cell.value())):
                                code, levels = definition
                                definitions[code] = definitions.get(code, frozenset()) | levels
                                self.cite(sheet, cell.row_index, cell.col_index)
                        legends[id(sheet.ws)] = definitions
                        classified.extend(rows)
        return classified, unresolved, legends

    def known_header_site(self, first: Item) -> EvidenceSource | None:
        """Only an entirely identified original header proves that it lacks a column."""
        if self.doc.path.suffix.lower() not in {".xlsx", ".xlsm"}:
            return None
        sheet, cols = first.sheet, first.columns
        header = self.section(sheet, "PFMEA失效区").resolved.header_row
        if first.row != header + 1 or set(cols.values()) != set(range(1, sheet.ws.max_column + 1)):
            return None
        aliases = {spec.canonical_name: {_norm(term) for term in (*spec.aliases, spec.canonical_name)} for spec in resources.DOCUMENT[2]}
        try:
            if any(_norm(sheet.ws.cell(header, col).value) not in aliases[name] or self.drawn(sheet, header, col) is not False for name, col in cols.items()):
                return None
        except (BadZipFile, KeyError, ValueError, TypeError, OSError, ParseError):
            return None
        return examined_range(self, sheet, header, 1, header, sheet.ws.max_column)


FORMATS = Rows.SUPPORTED_EXTENSIONS
TABLES = read_tables(Rows, Rows.EXTRA_RESOURCE, Rows.DOCUMENT_MODULE.PDF_SPECS, tuple(model.canonical_name for model in Rows.DOCUMENT_MODULE.DOCUMENT[0]))
