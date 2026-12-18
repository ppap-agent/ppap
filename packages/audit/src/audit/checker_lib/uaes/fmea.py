"""UAES U07: PFMEA clause checks; restrict special-characteristic coverage to the current material's own rows."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
from functools import cached_property
from pathlib import Path
from typing import Any, Literal
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from documents.files.printed import PrintedPage, printed_table, printed_text, printed_text_blocks, printed_words
from documents.pdf.scan_grid import CellInk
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
from audit.checker_lib.uaes.visual import dimension_text, read_dimension, shown_number
from audit.checker_lib.uaes.workbook_drawings import native_text_table
from audit.contracts import AuditInput, EvidenceSource, UnavailableSourceError
from audit.engine.rule_engine import ReadAbort, RuleContext, Sheet, Table
from audit.engine.rule_engine.context import unable
from audit.engine.rule_engine.contracts import ColumnModel
from audit.engine.rule_engine.resolver import label_prefix_match
from audit.models import ModelObservation, NormalizedBox, PdfPage
from audit.proofs import ReadFailure, RiskScores, SearchHit
from audit.tools import survey
from audit.tools.batch import has_unavailable_counterpart, original_name, unidentified_files, version_of
from audit.tools.compare import compact, normalized_text_key
from audit.tools.read import FormInputError, evidence_source, labelled_values
from audit.tools.row_calculation import number
from audit.tools.row_fields import agreed_header_roles, header_roles, header_rows
from audit.tools.scan_transcription import BLOCK_MARKS, UNREADABLE, TranscribedPage, read_field_views, single_language_excerpt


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


class HistoryIndex(ModelObservation):
    case_notes: list[str]
    revision_entries: list[str]
    unclear: list[Literal["case", "revision", "region"]]


class PanelHistory(HistoryIndex):
    panel: int
    anchor: str


class ScanHistory(ModelObservation):
    panels: list[PanelHistory]
    outside: HistoryIndex


class RevisionField(ModelObservation):
    placement: Literal["form_header", "approval", "history", "unknown"]
    label: str
    value: str


class RevisionFields(ModelObservation):
    fields: list[RevisionField]

    def only_document_fields(self, entries: list[str]) -> bool:
        """Only matching a second reading of every candidate can exclude it from the revision log."""
        printed = []
        for item in self.fields:
            if item.placement not in {"form_header", "approval"} or not meaningful(item.label) or not meaningful(item.value):
                return False
            printed.append(normalized_text_key(item.label + item.value))
        return bool(entries) and Counter(map(normalized_text_key, entries)) <= Counter(printed)


_REVISION_FIELDS = (
    "逐项查找本图与修改、修订、版本或变更有关的字段和记录，含页首、页尾和表外。"
    "逐字抄录标签 label 及其对应值 value，保留原语言、日期和标点。"
    "placement 按印刷位置区分表单基本信息 form_header、审批签署 approval、独立修订记录 history（含嵌在表头内的履历块）。"
    "同一条履历的版本、日期、内容或修改人均属 history。无法区分或看不清的线索保留并标 unknown，不推断。"
)


_SCAN_HISTORY = (
    "逐表填写 panels，panel 按局部图从 1 编号。anchor 从指定的蓝色行列号交点格抄一个连续词组，可选其中一种语言。"
    "从各表上方表头查到表尾、附录、批注、修订说明和履历，包含最后一条正文之后的区域。"
    "outside 单独核对整页中各表以外的区域，包括侧边或未单独放大的表。"
    "case_notes 逐项摘录历史案例输入、过往问题、投诉、类似产品经验及疑似线索。不要把当前工序的假设失效后果当历史引用。"
    "revision_entries 逐行摘录独立修改记录或履历线索，含不完整的记录。表单编号、编制、审批和封面日期本身不是修改记录。"
    "未见线索或记录用空数组。unclear 列出无法排除历史引用 case、修改记录 revision 或区域用途无法确认 region 的情况。"
    "不读取遮挡内容，仅正文分析明细的遮挡不妨碍核对表头和履历。"
)


@dataclass(frozen=True)
class PdfHistory:
    citation_scope: tuple[EvidenceSource, ...]
    revision: SearchHit | None
    revision_headings: tuple[EvidenceSource, ...]
    revision_scope: tuple[EvidenceSource, ...]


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


_SCORES = RiskScores.roles
_DESCRIPTIONS = ("失效后果", "预防控制", "探测控制")
_RATING_LABELS = {**_SCORES, "RPN": "RPN", "AP": "AP"}
_SHARED_ACTION = ("责任人", "目标日期")
_ACTION_CAPTIONS = {"建议措施": ("建议措施",), "责任人": ("责任人",), "完成日期": ("目标日期",), "责任人及完成日期": _SHARED_ACTION}
_REVISED = re.compile(r"改进后|改善后|措施后|复评|対策後|revised|afteractions?|['’′ʹ]$", re.I)
_RATING_NAMES = {role: re.compile(r"(?:" + "|".join(map(re.escape, resources.HEADERS[role])) + r")+") for role in _RATING_LABELS}
_IMPACT = re.compile("影響度|重要度|重大度")


def _revised_rating(label: str) -> bool | None:
    """Keep phase markers until after width folding. A quote or a second prime is ambiguous."""
    rest, markers = _REVISED.subn("", compact(label))
    if any(char in rest for char in "'‘’′ʹ"):
        return None
    return bool(markers)


def _rating_role(label: str) -> str | None:
    """A rating caption can repeat its name in another language. 'Detail' is not 'Det'."""
    raw = compact(label)
    if "..." in raw:
        return None
    key = normalized_text_key(_REVISED.sub("", raw))
    for role, code in _RATING_LABELS.items():
        short = code.lower()
        if key == short or _RATING_NAMES[role].fullmatch(key):
            return role
        if role == "严重度" and _RATING_NAMES[role].fullmatch(_IMPACT.sub("", key)):
            return role
        if role in _SCORES and any(_RATING_NAMES[role].fullmatch(rest) for rest in (key.removeprefix(short), key.removesuffix(short)) if rest != key):
            return role
    return None


@dataclass(frozen=True)
class ScoreLayout:
    header: int
    current: dict[str, int]
    actions: dict[str, int]

    def rating_columns(self) -> set[int]:
        initial = {col for role, col in self.current.items() if role in _SCORES}
        return initial | {col for role, col in self.actions.items() if role.removesuffix("'") in _RATING_LABELS.values()}


def _revision_band(main: dict[str, list[int]], sub: dict[str, list[int]]) -> set[int]:
    """A split action-results caption may leave the score group's half unread.

    Require a complete sibling group between the action and its risk value on this same header.
    """
    taken = sub.get("采取的措施", [])
    risk = sub.get("RPN", []) + sub.get("AP", [])
    if len(taken) != 1 or taken[0] not in main.get("措施结果", ()) or len(risk) != 1:
        return set()
    fields = [sub.get(role, []) for role in _SCORES]
    if any(len(cols) != 1 for cols in fields):
        return set()
    columns = {cols[0] for cols in fields}
    return columns if columns == set(range(taken[0] + 1, risk[0])) else set()


def _heading_complete(readings: tuple[str, ...]) -> bool:
    """Two clear dates cannot corroborate a single owner on the same caption."""
    whole = [normalized_text_key(v) for v in readings if v.strip() and "..." not in compact(v)]
    return len(whole) >= 2 and all(sum(any(word in text for word in resources.HEADERS[role]) for text in whole) != 1 for role in _SHARED_ACTION)


def _action_cues(words: tuple[str, ...]) -> set[str]:
    """A clipped word can justify a closer look, never assign a role on its own."""
    captions = [normalized_text_key(v) for v in words]
    starts = {part.casefold() for word in words for part in re.findall(r"\w+(?=…|\.\.\.)", word)}
    return {
        role
        for role, labels in resources.ACTION_FIELDS.items()
        if any(label in caption or label.startswith(tuple(starts)) for label in labels for caption in captions)
        and not any(word in caption for word in resources.EXCLUDED.get(role, ()) for caption in captions)
    }


def _rating_cue(words: tuple[str, ...]) -> str | None:
    """Use one intact rating name to request an independent reading of its role."""
    if any(_revised_rating(text) is not False for text in words):
        return None
    names = [word for word in words if "..." not in compact(word)]
    roles = {_rating_role(name) for name in names}
    if len(roles) == 1 and any(len(normalized_text_key(name)) > 1 for name in names):
        return roles.pop()
    return None


def _scan_score_layout(sheet: ScanSheet) -> ScoreLayout | None:
    """Read the two role inventories independently. No other panel supplies a missing heading."""

    def normalized(label: str) -> str:
        if role := _rating_role(label):
            return resources.HEADERS[role][0]
        text = "…".join(normalized_text_key(part) for part in _REVISED.sub("", compact(label)).split("..."))
        if "control" in text and "detection" in text:
            return "controlsdetection"
        return text

    def heading(label: str, readings: tuple[str, ...]) -> str:
        # A lone abbreviation amid illegible glyphs or an ambiguous translation
        # needs a full role in the independent reading of this very cell.
        text = normalized_text_key(label)
        if "..." in compact(label):
            return label
        for role, letter in _SCORES.items():
            if text.strip("■") == letter.lower() or (role == "严重度" and _IMPACT.fullmatch(text)):
                if any(peer != label and _rating_role(peer) == role for peer in readings):
                    return role
        return label

    headings = {key: tuple(heading(label, values) for label in values) for key in sheet.observations if len(values := sheet.visible_readings(key)) >= 2 and all(values)}
    candidates: dict[int, dict[str, list[int]]] = {}
    identified = {(r, c): roles for r, c, roles in agreed_header_roles(headings, resources.HEADERS, exact=_RATING_LABELS, shared=_SHARED_ACTION, normalize=normalized, exclude=resources.EXCLUDED)}
    for key, roles in sheet.heading_roles.items():
        # A field interpretation cannot replace a different printed role. Check
        # this again after an independent survey, which can add contradictory text.
        words = sheet.visible_readings(key)
        if roles != (_rating_cue(words),) and not set(roles) <= _action_cues(words):
            continue
        printed = {(1, i): v for i, v in enumerate(words)}
        seen = header_roles(printed, resources.HEADERS, exact=_RATING_LABELS, normalize=normalized)
        if all(set(group) <= set(roles) for _, cells in seen for group in cells.values()):
            identified[key] = roles
    for (row, column), roles in identified.items():
        merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, column)
        if merged and merged.min_col != merged.max_col and roles != ("措施结果",):
            continue  # A group caption cannot assign a field to its leftmost child.
        for role in roles:
            candidates.setdefault(row, {}).setdefault(role, []).append(column)
    headers = [(row, fields) for row, fields in candidates.items() if fields.keys() & {"失效模式", "失效起因", "失效后果"} and (len(fields) >= 4 or len(fields) >= 3 and fields.keys() & {"RPN", "AP"})]
    if len(headers) != 1:
        return None
    header, main = headers[0]
    positions = {name: cols.copy() for name, cols in main.items()}
    # A shared main heading ends where its vertically merged labels end.
    anchors = {col for name in ("失效模式", "失效起因", "失效后果") for col in positions.get(name, ())}
    bottom = min((m.max_row for m in sheet.ws.merged_cells.ranges if m.min_row == header and m.min_col in anchors), default=header)
    for row in range(header + 1, bottom + 1):
        sub = candidates.get(row, {})
        revised = _revision_band(positions, sub)
        for role, more in sub.items():
            for col in more:
                # "Detection" underneath "Process Controls" names the control,
                # not the score. Do not bind a subheading without its parent.
                assigned = role
                if role in _SCORES:
                    parent = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, header, col)
                    key = (header, parent.min_col if parent else col)
                    group = headings.get(key)
                    if not group and col not in revised:
                        continue
                    if group and role == "探测度" and all("control" in compact(label) or "控制" in label for label in group):
                        assigned = "探测控制"
                    elif group and not all(
                        any(word in normalized(label) for word in (*resources.HEADERS["措施结果"], "评分", "ratings"))
                        or (col in revised and normalized(label) in {"结果", "結果", "results", "結果results"})
                        for label in group
                    ):
                        continue
                positions.setdefault(assigned, []).append(col)
    # Explicit after-action headings survive even if a neighbouring separator
    # is missing. A disputed marker cannot establish either scoring phase.
    phase = {}
    for role in _RATING_LABELS:
        for col in positions.get(role, ()):
            # Role aliases can discard the prime in S′. Read the phase from the same original cell.
            sites = ((row, col) for row in range(header, bottom + 1) if col in candidates.get(row, {}).get(role, ()))
            marks = {_revised_rating(label) for site in sites for label in sheet.visible_readings(site)}
            phase[col] = marks.pop() if len(marks) == 1 else None
    action_roles = ("建议措施", "责任人", "目标日期", "采取的措施")
    separators = [col for role in (*action_roles, "措施结果") for col in positions.get(role, ())]
    separators.extend(col for col, revised_score in phase.items() if revised_score is not False)
    if not separators:
        separators = [min(positions[role]) + 1 for role in ("RPN", "AP") if len(positions.get(role, ())) == 2]
    if not separators:
        # An unbroken group from failure identity to a single risk value
        # stands on its own, even if a later action heading is disputed.
        risks = positions.get("RPN", []) + positions.get("AP", [])
        if len(risks) == 1 and all(len(positions.get(role, ())) == 1 for role in _SCORES):
            covered = {col for columns in positions.values() for col in columns}
            if min(anchors) < min(phase) and max(phase) == risks[0] and set(range(min(anchors), risks[0])) <= covered:
                separators.append(risks[0] + 1)
    stop = min(separators, default=0)
    current: dict[str, int] = {}
    actions: dict[str, int] = {}
    for role, columns in positions.items():
        before = [col for col in columns if col < stop or (not stop and role in ("失效模式", "失效起因", "失效后果", "预防控制", "探测控制"))]
        if len(before) == 1:
            (actions if role in ("RPN", "AP") else current)[role] = before[0]
        if role in action_roles and len(columns) == 1:
            actions[role] = columns[0]
    starts = positions.get("措施结果", [])
    if taken := actions.get("采取的措施"):
        starts = [taken + 1]
    for role, label in _RATING_LABELS.items():
        after = [col for col in positions.get(role, ()) if phase[col] or (phase[col] is False and len(starts) == 1 and col >= starts[0])]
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
    native_actions: dict[str, int] = field(default_factory=dict)

    def where(self) -> str:
        return f"PFMEA“{self.sheet.title}”第{self.row}行"

    def scored(self) -> bool:
        return any(bool(self.values.get(name)) and self.values.get(name) != UNREADABLE for name in _SCORES)


@dataclass(frozen=True)
class PartHeader:
    """Resolve the identity across the whole PFMEA, retaining every competing original."""

    candidates: tuple[tuple[str, EvidenceSource], ...]

    @property
    def number(self) -> str | None:
        values = {number for number, _ in self.candidates}
        return next(iter(values)) if len(values) == 1 else None

    @property
    def sources(self) -> tuple[EvidenceSource, ...]:
        return tuple(site for _, site in self.candidates)


@dataclass(frozen=True)
class Characteristic:
    """A counterpart row keeps its original role, ownership and matching keys together."""

    document_id: str
    title: str
    row: int
    name: Place
    spec: str
    mark: str | None
    role: Literal["product", "process", "plan"]
    operation: str = ""
    owner: EvidenceSource | None = None
    origin: str = ""

    @property
    def document(self) -> str:
        return "PGQP1" if self.role == "plan" else "特殊特性清单"

    @property
    def line(self) -> str:
        return f"第{self.row}行" + (f"（{self.origin}）" if self.origin else "")

    @property
    def where(self) -> str:
        return f"{self.document}“{self.title}”{self.line}"

    @property
    def named_line(self) -> str:
        return f"《{self.title}》{self.line}"


@dataclass(frozen=True)
class DrawnFeature:
    where: str
    name: str | None
    dimension: str | None
    mark: Place
    sources: tuple[EvidenceSource, ...]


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
PLACEHOLDERS = {_norm(word) for word in (*PLACEHOLDER_WORDS, "□", "☐", *BLOCK_MARKS)}


# Bilingual forms can repeat the same absence in either language order.
_ABSENCE = re.compile(r"(?:无|没有|なし|none)(?:[:|/、]?(?:无|没有|なし|none))?")


_DATE = re.compile(r"\d{2,4}\s*[./\-年]\s*\d{1,2}(?:\s*[./\-月]\s*\d{1,2}(?:\s*日)?|\s*月)?|\d{1,2}\s*[./月]\s*\d{1,2}\s*日?|\bW\d{1,2}\b|第\d+周", re.I)


def placeholder(value: Any) -> bool:
    return _norm(value) in PLACEHOLDERS


def explicit_absence(value: Any) -> bool:
    """Only standalone negatives, including parallel translations, establish absence."""
    return bool(_ABSENCE.fullmatch(_norm(value)))


def written_instruction(value: str) -> bool:
    """Only a standalone work instruction, without a second control in either language."""
    return bool(
        re.fullmatch(
            r"(?:作業(?:手順書|指導書|基準書?|標準書?)(?:の?作成)?\s*)?"
            r"(?:preparation of (?:an? )?(?:operation manual|operation standard|work instructions?)|work instructions?)",
            " ".join(value.casefold().split()),
        )
    )


def substantive(value: Any) -> bool:
    text = _norm(value)
    return text not in PLACEHOLDERS and not explicit_absence(text) and bool(re.search(r"[0-9a-z一-鿿]", text))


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


_CLASS_CODE = r"(?:[1235]|cc|sc(?:/[12])?|yc|ys|★)"
_CLASS_SUFFIX = re.compile(rf"(?<![a-z0-9.]){_CLASS_CODE}(?:[\s,、]+{_CLASS_CODE})*\s*(?=\(|$)", re.I)


def _feature_text(value: Any) -> str:
    text = unicodedata.normalize("NFKC", "" if value is None else str(value))
    text, numbered = _SERIAL.subn("", text.strip())
    suffix = _CLASS_SUFFIX.search(text)
    if not suffix:
        return text
    prefix = text[: suffix.start()]
    # A lone digit attached to an unnumbered name can identify the feature itself (端面1 vs 端面2).
    if not numbered and suffix[0].strip().isdigit() and prefix and prefix[-1].isalnum():
        return text
    return prefix.rstrip(" ,、") + text[suffix.end() :]


def characteristic_name(value: Any) -> str:
    """A line break can wrap the name itself. Only a complete name proves the match."""
    return _norm(_feature_text(value))


def name_readings(value: Any) -> set[str]:
    """A single language of a bilingual name can locate a candidate for review."""
    text = re.sub(r"(?<=[一-鿿])\s+(?=[一-鿿])", "", _feature_text(value))
    return {label for label in operation_labels(text) if label == _norm(text) or single_language_excerpt(text, label)}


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

    @cached_property
    def score_descriptions(self) -> dict[tuple[str, str], str | ReadFailure | None]:
        """One clause read, including supplemental scans. Locations remain specific to each row."""
        return {}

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
            obscured: list[fitz.Rect] = []
            words = printed_words(page, clip=column, obscured=obscured)
            if any(mask.intersects(band) for mask in obscured):
                return None
            if [word[4] for word in words] != item.values[name].split():
                return None
            matches = [word for word in words if band.intersects(fitz.Rect(word[:4]))]
            if len(matches) != 1 or not band.contains(fitz.Rect(matches[0][:4])):
                return None
            return self.facts.reads.record(native_pdf_locator(page, band), matches[0][4])

    def score_panels(self, selection: RiskScores, focus: Callable[[PdfPage], str | ReadFailure | None]) -> tuple[ScanSheet, ...]:
        """Resolve roles before reading the controls that define comparable rows."""
        import fitz

        panels = self.facts.scan_sheets()
        if not panels:
            return ()
        version = self.doc.file_version_id
        pages = [scan for number in sorted({s.page for s in panels}) if (scan := self.facts.transcribed_page(version, number))]
        targets: dict[PdfPage, tuple[ScanSheet, tuple[int, int]]] = {}

        def request(sheet: ScanSheet, row: int, column: int) -> None:
            span = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, column)
            if span and span.min_col != span.max_col:
                return
            key = (span.min_row if span else row, column)
            if key in sheet.sites:
                targets[sheet.sites[key]] = sheet, key

        def complete(*, headings: bool) -> None:
            wanted = {site: sheet.observations[key] if headings else sheet.independent_views(key) for site, (sheet, key) in targets.items()}
            cropped = {site for site, (sheet, key) in targets.items() if not headings and key not in sheet.without_crop}
            for site, texts in read_field_views(self.doc.path, version, pages, wanted, cropped=cropped, heading_complete=_heading_complete if headings else None).items():
                sheet, key = targets[site]
                if headings:
                    # A visible label can prove a role, never fill in a masked cell.
                    sheet.observations[key] += tuple(t for t in texts if t.strip())
                else:
                    for text in texts:
                        sheet.corroborate({key: text}, view="crop")
            targets.clear()

        layouts = [_scan_score_layout(s) for s in panels]
        for sheet, layout in zip(panels, layouts, strict=True):
            if not layout:
                # Revisit incomplete rows with local heading evidence even when
                # the first readings could not establish the table's identity.
                captions = {key: " ".join(sheet.visible_readings(key)) for key in sheet.observations}
                for row, roles in header_roles(captions, resources.HEADERS, normalize=normalized_text_key, exclude=resources.EXCLUDED):
                    if len(roles) >= 2:
                        for r, col in sheet.sites:
                            if r == row and self.raw(sheet, row, col) == UNREADABLE:
                                request(sheet, row, col)
                continue
            bound = set(layout.current.values()) | set(layout.actions.values())
            revised = {"S'", "O'", "D'"} <= layout.actions.keys() and bool({"RPN'", "AP'"} & layout.actions.keys())
            current = {"失效模式", "失效起因", "失效后果", "预防控制", "探测控制", *_SCORES} <= layout.current.keys()
            actions = {"建议措施", "责任人", "目标日期", "采取的措施"} <= layout.actions.keys() and bool({"RPN", "AP"} & layout.actions.keys())
            if current and actions and revised:
                continue
            shared = {layout.actions[role] for role in _SHARED_ACTION if role in layout.actions} if not all(role in layout.actions for role in _SHARED_ACTION) else set()
            for row, col in sheet.sites:
                group = not revised and col == layout.actions.get("采取的措施") and row < layout.header
                if row <= layout.header and (col not in bound or col in shared or group) and (self.raw(sheet, row, col) == UNREADABLE or col in shared):
                    request(sheet, row, col)
        if targets:
            complete(headings=True)
            layouts = [_scan_score_layout(s) for s in panels]

        def identify(captions: dict[str, tuple[str, ...]], alternatives: tuple[str, ...]) -> None:
            if not targets:
                return
            with fitz.open(self.doc.path) as doc:
                for page in pages:
                    addresses = {i: targets[site] for i, site in enumerate(page.text_sites(doc[page.page - 1])) if site and site in targets}
                    for i, role in page.identify_headings(self.doc.path, version, set(addresses), (*captions, *alternatives)).items():
                        sheet, key = addresses[i]
                        if role in captions:
                            sheet.heading_roles[key] = captions[role]
            targets.clear()

        # A field interpretation must be supported by this heading. Neither
        # adjacent columns nor a second panel can supply missing captions.
        for sheet, layout in zip(panels, layouts, strict=True):
            if not layout or resources.ACTION_FIELDS.keys() <= layout.actions.keys():
                continue
            for key, values in sheet.observations.items():
                row, col = key
                if row <= layout.header and any("..." in compact(v) for v in values) and _action_cues(sheet.visible_readings(key)) - layout.actions.keys():
                    request(sheet, row, col)
        identify(_ACTION_CAPTIONS, ("实际完成日期", "已采取的措施"))
        for sheet, layout in zip(panels, layouts, strict=True):
            if not layout:
                continue
            bound = set(layout.current.values()) | set(layout.actions.values())
            for row, col in sheet.observations:
                if row <= layout.header and col not in bound and _rating_cue(sheet.visible_readings((row, col))):
                    request(sheet, row, col)
        identify({role: (role,) for role in _RATING_LABELS}, ("预防控制", "探测控制", "复评严重度", "复评频度", "复评探测度", "日期", "其他"))
        layouts = [_scan_score_layout(s) for s in panels]
        # A newly legible rating can activate a control or action check on this same row.
        for sheet, layout in zip(panels, layouts, strict=True):
            if not layout:
                continue
            ratings = layout.rating_columns()
            sheet.require_local(after=layout.header, columns=ratings)
            for key, ink in sheet.marked.items():
                row, col = key
                if row <= layout.header or col not in ratings or ink is not CellInk.TRACES:
                    continue
                if len(sheet.independent_views(key)) < 2 and sheet.visible_readings(key) == sheet.observations[key] and sheet.ws.cell(*key).value == UNREADABLE:
                    request(sheet, row, col)
        # Show tiny glyphs with their own printed column. A newly readable
        # digit with no prior observation still needs a second view.
        for site, (sheet, key) in tuple(targets.items()):
            if isinstance(text := focus(site), str):
                sheet.corroborate({key: text}, view="crop")
                if len(sheet.observations[key]) == 1:
                    continue
            del targets[site]
        if targets:
            complete(headings=False)
        for sheet, layout in zip(panels, layouts, strict=True):
            if not layout:
                continue
            grade = selection.grading(layout.actions)
            for row in range(layout.header + 1, sheet.ws.max_row + 1):
                initial = {name: self.integer(self.raw(sheet, row, col)) for name, col in layout.current.items() if name in _SCORES}
                if any(n is not None for n in initial.values()):
                    for control in ("预防控制", "探测控制"):
                        control_col = layout.current.get(control)
                        if control_col and self.raw(sheet, row, control_col) == UNREADABLE:
                            request(sheet, row, control_col)
                risk = self.raw(sheet, row, layout.actions[grade]) if grade else None
                if selection.requires_action(severity=initial.get("严重度"), rpn=self.integer(risk) if grade == "RPN" else None, ap=_norm(risk).upper() if grade == "AP" else None):
                    for role in resources.ACTION_FIELDS:
                        if (action_col := layout.actions.get(role)) and self.raw(sheet, row, action_col) == UNREADABLE:
                            request(sheet, row, action_col)
        if targets:
            complete(headings=False)
        return panels

    def _agreed_control(self, sheet: ScanSheet, row: int, column: int, role: str) -> EvidenceSource | None:
        """Different transcriptions of a bilingual cell can agree on one explicit control fact."""
        if sources := self.agreed_absence(sheet, row, column, role):
            return sources[0]
        if role != "预防控制" or not self.score_slot(sheet, row, column):
            return None
        span = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, column)
        key = (span.min_row if span else row, column)
        words = sheet.visible_readings(key)
        if len(words) >= 2 and all(written_instruction(text) for text in words):
            return self.facts.reads.record(sheet.sites[key], words[0], visual=True)
        return None

    def score_items(self, panels: tuple[ScanSheet, ...]) -> tuple[list[Item], list[str]]:
        """Keep every gridded panel independent, including those with only some roles bound."""
        if not panels and not self.facts.unlocated_scans:
            native_gaps: list[str] = []
            return self.items(self.scope, score_gaps=native_gaps), native_gaps
        items: list[Item] = []
        gaps = [f"第{number}页的失效分析表未能读取。" for number in self.unread_pages() if number not in self.facts.unlocated_scans]
        gaps.extend(f"第{number}页扫描表未能定位原格，不能确认评分或缺项。" for number in self.facts.unlocated_scans)
        missing_native = set(self.facts.native_pages)
        try:
            for page, native in self.facts.native_neighbors():
                try:
                    items.extend(self.items(native, score_gaps=gaps))
                except ReadAbort as stop:
                    if stop.failed:
                        raise
                    continue
                missing_native.discard(page)
        except FormInputError:
            gaps.extend(f"第{number}页原生表转换失败，未能读取失效明细行。" for number in sorted(missing_native))
        else:
            gaps.extend(f"第{number}页原生表未能定位失效明细行。" for number in sorted(missing_native))
        for sheet in panels:
            layout = _scan_score_layout(sheet)
            if layout is None:
                gaps.append(f"{sheet.title}的失效分析表头或措施前后分界未读清。")
                continue
            # A survey may have bound an additional rating column.
            sheet.require_local(after=layout.header, columns=layout.rating_columns())
            columns = layout.current
            missing = [role for role in ("失效模式", "失效起因", "失效后果", "预防控制", "探测控制") if role not in columns]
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
                unread = {role for role in _DESCRIPTIONS if values.get(role) == UNREADABLE}
                controls: dict[str, EvidenceSource] = {role: site for role in ("预防控制", "探测控制") if role in unread and (site := self._agreed_control(sheet, row, bound.current[role], role))}
                items.append(Item(sheet, row, values, bound.current, frozenset(unread - controls.keys()), controls, bound))
            if len(items) == count:
                gaps.append(f"{sheet.title}未能定位失效明细行。")
        return items, gaps

    def items(self, ctx: RuleContext | Sheet, *, score_gaps: list[str] | None = None, by_step: bool = False) -> list[Item]:
        """Every failure item of every PFMEA table, the trailing legend/revision rows removed."""
        scoring = score_gaps is not None
        prior_gaps = len(score_gaps or ())
        found: list[Item] = []
        for sheet in (ctx,) if isinstance(ctx, Sheet) else self.sheets(ctx):
            section = self.section(sheet, "PFMEA失效区")
            columns = section.columns(optional=tuple(spec.canonical_name for spec in resources.DOCUMENT[2]))
            required = ("失效模式",) if scoring else ("失效模式", *_SCORES)
            if missing := [name for name in required if name not in columns]:
                raise unable(f"PFMEA“{sheet.title}”未能定位{'、'.join(missing)}列，检查程序未能读取，需人工复核。")
            positions = {name: col.header_col for name, col in columns.items()}
            if scoring:
                # The workbook resolver can find a column by substring. Only an
                # initial rating caption may supply the operand, even without an action band.
                for name in _SCORES.keys() & columns.keys():
                    col = columns[name]
                    label = compact(self.raw(sheet, col.data_start_row - 1, col.header_col))
                    if _revised_rating(label) is not False or (_rating_role(label) != name and all(label != compact(a) for a in sheet.ctx.resource.columns[name].aliases)):
                        del positions[name]
            native_actions: dict[str, int] | None = None if scoring else {}
            role_columns = tuple(positions.values())
            items: list[Item] = []
            previous: dict[str, str] = {}
            step_col = self.step_column(sheet) if by_step else None
            if by_step and step_col is None:
                operation = section.columns(optional=("分析工序",)).get("分析工序")
                step_col = operation.header_col if operation else None
            step = ""
            for row in section.rows_from(columns):
                if step_col and (written := _norm(self.raw(sheet, row.row_index, step_col))) and written != step:
                    # A new operation cannot borrow unmerged fields from its predecessor.
                    step, previous = written, {}
                cells, unresolved = {}, set()
                for name in columns:
                    try:
                        cells[name] = row.cell(name)
                    except ReadAbort as stop:
                        if not scoring or not stop.unread or name not in _DESCRIPTIONS:
                            raise
                        unresolved.add(name)
                # A control may be the leftmost cell of a join with a risk or
                # action column. Its own anchor alone cannot prove its role.
                if native_actions is None:
                    native_actions = self.header_columns(sheet, row.row_index)
                    role_columns = (*role_columns, *native_actions.values())
                joined = {name for name, col in positions.items() if self._spans_roles(sheet, row.row_index, col, role_columns)}
                own = {name for name, cell in cells.items() if cell.row == row.row_index and name not in joined}
                values = {name: meaningful(cell.value) and str(cell.value).strip() for name, cell in cells.items()}
                # A wrapped line of a merged item adds no mode, cause or score of its own.
                if not any(values[name] for name in ("失效模式", "失效起因", *_SCORES) if name in own):
                    continue
                if joined:
                    if scoring:
                        unresolved.update(joined.intersection(_DESCRIPTIONS))
                    for name in joined.intersection(("失效模式", "失效起因", *_SCORES, *_DESCRIPTIONS)):
                        values[name] = UNREADABLE if scoring else ""
                if not values["失效模式"]:
                    # A continuation can carry context. Only an actual merge can supply a score.
                    for name in ("失效模式", "失效后果"):
                        if name in values and not values[name]:
                            values[name] = previous.get(name, "")
                if "失效起因" in values and not values["失效起因"]:
                    values["失效起因"] = previous.get("失效起因", "")
                for name in ("功能", "要求"):
                    if name in values and not values[name]:
                        values[name] = previous.get(name, "")
                previous = values
                items.append(Item(sheet, row.row_index, values, positions, frozenset(unresolved), native_actions=native_actions))
            found.extend(self.without_footer(sheet, items, score_gaps))
        if not found and len(score_gaps or ()) == prior_gaps:
            raise unable("PFMEA没有可读取的失效分析行，不能按空范围判定，需人工复核。")
        return found

    def without_footer(self, sheet: Sheet, items: list[Item], score_gaps: list[str] | None) -> list[Item]:
        """A footer heading can close the table at its own row, never at the last rating."""
        words = {word.casefold() for word in resources.FOOTER_MARKERS} | {"编制", "作成", "审核", "审批", "批准", "签字", "备注", "图例"}

        def heading(value: Any) -> bool:
            label = " ".join(str(value).casefold().replace("：", ":").partition(":")[0].split())
            return label in words or label.endswith((" revision reason", " 修改说明", " made by", " prepared by", " audit", " approve", " approved by"))

        def revision_heading(value: Any) -> bool:
            if heading(value):
                return True
            label = " ".join(str(value).casefold().replace("：", ":").partition(":")[0].split())
            return label in {"日期", "日期 date", "date", "版本号", "版本号 rev.", "版本号 rev", "rev.", "rev"} or any(
                token in label for token in ("改版理由", "修改内容", "修订内容", "变更内容", "revision reason")
            )

        def merge_cols(r: int, c: int) -> tuple[int, int]:
            span = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, r, c) if sheet.ctx.ops else None
            return (span.min_col, span.max_col) if span else (c, c)

        # A sign-off label may sit directly under a score column.
        last = len(items) - 1
        while last >= 0:
            item = items[last]
            if item.scored() and not all(heading(item.values[role]) for role in _SCORES if item.values.get(role) and item.values.get(role) != UNREADABLE):
                break
            last -= 1
        trailing = items[last + 1 :]
        if not trailing:
            return items
        rows, columns = sheet_extent(sheet)
        boundary = rows + 1
        caption_spans: set[tuple[int, int]] = set()
        row_cells: dict[int, list[tuple[int, Any]]] = {}
        for cell in sheet.scan_non_empty(row_min=trailing[0].row, row_max=rows, col_min=1, col_max=columns):
            row_cells.setdefault(cell.row_index, []).append((cell.col_index, cell.value()))
        # A note next to a business entry cannot close the table. Accept either a leading footer heading
        # or a dedicated multi-column revision/sign-off caption bar (>=2 revision captions including >=1 footer heading).
        for row_idx in sorted(row_cells):
            entries = [(col_idx, val) for col_idx, val in row_cells[row_idx] if _norm(val) not in resources.REVISION_FIELDS["版本"]]
            if not entries:
                continue
            if heading(entries[0][1]):
                boundary = row_idx
                break
            rev_cols = [col_idx for col_idx, val in entries if revision_heading(val)]
            if len(rev_cols) >= 2 and any(heading(val) for _, val in entries):
                boundary = row_idx
                caption_spans = {span for col_idx in rev_cols if (span := merge_cols(row_idx, col_idx))[1] > span[0]}
                break
        if caption_spans and boundary <= rows:
            # Bottom-up revision blocks place revision entry rows directly above their multi-column caption bar.
            for candidate_row in range(boundary - 1, trailing[0].row - 1, -1):
                cells_here = row_cells.get(candidate_row, ())
                if not cells_here:
                    boundary = candidate_row
                    continue
                row_spans = {merge_cols(candidate_row, col_idx) for col_idx, _ in cells_here}
                if row_spans & caption_spans:
                    boundary = candidate_row
                else:
                    break
        kept = items[: last + 1]
        unknown = []
        for item in trailing:
            if item.row >= boundary:
                break
            cause = item.columns.get("失效起因")
            if cause and self.anchored_here(sheet, item.row, cause) and substantive(self.raw(sheet, item.row, cause)) and item.values.get("失效起因") != UNREADABLE:
                kept.append(item)
            else:
                unknown.append(item)
        if unknown and ((kept and kept[-1].row > unknown[0].row) or self.footer_seen(sheet, unknown[0].row) is not True):
            for item in unknown:
                reason = f"{self.at(item, '失效模式', '失效起因')}未填S/O/D，无法确认是表尾图例、履历还是失效项，需人工复核。"
                if score_gaps is None:
                    raise unable(reason)
                score_gaps.append(reason)
        return kept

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
        values = (str(sheet.ws.cell(cell.row_index, cell.col_index).value).strip() for cell in sheet.scan_non_empty(row_min=row, row_max=rows, col_min=1, col_max=cols))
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
                    for block in self.outside_failure_table(printed_text_blocks(page)):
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

    def _scan_history(self, page, scan: TranscribedPage) -> tuple[ScanHistory, EvidenceSource] | None:
        """Bind each visual panel to a word independently transcribed in that physical grid."""
        if not survey.enabled(ScanHistory) or len(scan.pair.grids) != len(scan.visible.tables):
            return None
        tables = [
            [(r, c, text) for r, row in enumerate((columns, *body), 1) for c, text in enumerate(row, 1) if text != UNREADABLE and re.search(r"[a-zA-Z一-鿿]{3}", text)]
            for _, columns, body in scan.visible.tables
        ]
        if not all(tables):
            return None
        anchors = []
        for i, cells in enumerate(tables, 1):
            others = {compact(value) for other in tables if other is not cells for _, _, value in other}
            row, col, text = min(cells, key=lambda cell: (compact(cell[2]) in others, len(cell[2])))
            anchors.append((f"表{i}第{row}行第{col}列", text))
        view = survey.read_panels(self.doc, page, scan, _SCAN_HISTORY + "各表 anchor 位置为" + "、".join(key for key, _ in anchors), ScanHistory)
        if not view or len(view[0].panels) != len(anchors):
            return None
        for i, (panel, (_, text)) in enumerate(zip(view[0].panels, anchors, strict=True), 1):
            if panel.panel != i or len(compact(panel.anchor)) < 3 or not survey.has_anchor(panel.anchor, text):
                return None
        return view

    @cached_property
    def pdf_history(self) -> PdfHistory:
        """A signed revision is a local witness. Citation absence requires every page."""
        import fitz
        from documents.pdf.observations import native_form_text

        regions: list[EvidenceSource] = []
        complete = True
        revision = None
        headings: list[EvidenceSource] = []
        indexed_pages = 0
        candidates: list[tuple[TranscribedPage, int, EvidenceSource, list[str]]] = []
        with fitz.open(self.doc.path) as document:
            page_count = len(document)
            for page in document:
                text = native_form_text(page)
                if text:
                    heading = next((line for line in text.splitlines() if re.search(r"(?:修改|更改|修订|变更)(?:履历|记录)|revisionhistory|changelog", _norm(line))), None)
                    if heading:
                        headings.append(evidence_source(self.doc.file_version_id, native_pdf_locator(page), heading.strip()))
                if text is None:
                    obscured: list[fitz.Rect] = []
                    text = printed_text(page, obscured=obscured)
                    scan = self.facts.transcribed_page(self.doc.file_version_id, page.number + 1)
                    if scan and scan.pair.grids:
                        indexed = self._scan_history(page, scan)
                        if not indexed or obscured:
                            complete = False
                            continue
                        layout, source = indexed
                        regions.append(source)
                        # A page index finds candidates, not an aligned record or a specific citation.
                        areas = (*layout.panels, layout.outside)
                        if any(area.case_notes or {"case", "region"}.intersection(area.unclear) for area in areas):
                            complete = False
                        if not text.strip():
                            if layout.outside.revision_entries:
                                headings.append(source)
                            if not any({"revision", "region"}.intersection(area.unclear) for area in areas):
                                indexed_pages += 1
                                candidates.extend((scan, i, source, part.revision_entries) for i, part in enumerate(layout.panels) if part.revision_entries)
                            continue
                    elif not text.strip():
                        complete = False
                        continue
                    view = survey.read_page(self.doc, page, _PAGE_HISTORY, PageHistoryLayout, magnify_figures=True)
                    if view and not revision and view[0].signed_revision and "signature" in view[0].illustrations and not any(g.role in {"unknown", "revision"} for g in view[0].unclear):
                        revision = self._signed_revision(page, view[0].signed_revision, view[1])
                    if obscured or not view or not self._history_layout(view[0], text):
                        complete = False
                        continue
                    regions.append(view[1])
                # Check the whole page, including text outside converted tables and citations split across blocks.
                # An unresolved citation anywhere precludes a complete negative search.
                joined = _norm(text)
                if any(_norm(word) in joined for word in _LESSONS) or self.vague(text):
                    complete = False
                # A cited corrective-action report may identify the case without a "lessons learned" heading.
                if any(re.search(r"(?<![a-z0-9])8D(?![a-z0-9])", block[4], re.I) for block in self.outside_failure_table(printed_text_blocks(page))):
                    complete = False
                regions.append(evidence_source(self.doc.file_version_id, native_pdf_locator(page, page.rect), ""))
            # Complete the page inventory before spending another read on any individual lead.
            for scan, index, source, entries in candidates:
                details = survey.read_panel(self.doc, document[scan.page - 1], scan, index, _REVISION_FIELDS, RevisionFields)
                if not details or not details[0].only_document_fields(entries):
                    headings.append(details[1] if details else source)
        self.facts.reads.include(regions)
        return PdfHistory(tuple(regions) if complete else (), revision, tuple(headings), tuple(regions) if indexed_pages == page_count and not headings else ())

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
            data = printed_table(page, table)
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
                rows = [(i, row.cells) for i, row in enumerate(table.rows) if any((cell := row.cells[j]) and slot[1] <= cell[1] < slot[3] and data[i][j] != "" for j in fields.values())]
                if len(rows) != 1:
                    continue
                ((i, row_cells),) = rows
                values = {name: data[i][j] for name, j in fields.items()}
                if not all(map(substantive, values.values())) or not _DATE.fullmatch(values["日期"] or ""):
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
    def raw(sheet: Sheet, row: int, column: int) -> Any:
        merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, column) if sheet.ctx.ops is not None else None
        if isinstance(sheet, ScanSheet) and merged and merged.min_col != merged.max_col:
            return UNREADABLE  # One image spanning independent fields cannot establish either one.
        anchor = (merged.min_row, merged.min_col) if merged else (row, column)
        value = sheet.ws.cell(*anchor).value
        if isinstance(sheet, ScanSheet) and merged and _norm(value) in BLOCK_MARKS:
            # A multi-row mask may itself have covered the divider.
            return UNREADABLE
        return value

    @staticmethod
    def _spans_roles(sheet: Sheet, row: int, col: int, positions: Iterable[int]) -> bool:
        span = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, col) if sheet.ctx.ops else None
        return bool(span and span.min_col != span.max_col and any(other != col and span.min_col <= other <= span.max_col for other in positions))

    def bound_value(self, item: Item, row: int, name: str, columns: Mapping[str, int]) -> Any:
        """A wide field may have one heading, including a combined owner/date heading."""
        col = columns[name] if name in columns else item.columns[name]
        if not isinstance(item.sheet, ScanSheet) and self._spans_roles(item.sheet, row, col, (*item.columns.values(), *columns.values())):
            return UNREADABLE
        return self.raw(item.sheet, row, col)

    def agreed_absence(self, sheet: Sheet, row: int, column: int, role: str) -> tuple[EvidenceSource, ...]:
        """Independent readings can establish absence without establishing an exact transcription."""
        if not isinstance(sheet, ScanSheet):
            return ()
        span = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, column)
        if span and span.min_col != span.max_col:
            return ()
        anchor = (span.min_row if span else row, column)
        readings = sheet.visible_readings(anchor)
        location = sheet.sites.get(anchor)

        # A standalone mark supplies neither an owner nor a date. It cannot
        # establish that the process has no preventive or detection control.
        def absent(text: str) -> bool:
            return explicit_absence(text) or (role in _SHARED_ACTION and _norm(text) in {"-", "—", "/", ".", "。", "na", "n/a"})

        if not location or len(readings) < 2 or not all(absent(text) for text in readings):
            return ()
        return tuple(self.facts.reads.record(location, text, visual=True) for text in dict.fromkeys(readings))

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

    def revision_lines(self, item: Item, row: int, columns: Mapping[str, int]) -> list[dict[str, Any]]:
        """Only align parallel printed lines within the same physical row band."""
        sheet = item.sheet
        raw = {name: self.bound_value(item, row, name, columns) for name in columns if name.endswith("'")}
        lines = {name: str(value).strip().splitlines() for name, value in raw.items()}
        count = max(map(len, lines.values()), default=0)
        if count < 2:
            return [raw]
        if not {"S'", "O'", "D'"} <= lines.keys() or any(len(parts) != count or not all(part.strip() for part in parts) for parts in lines.values()):
            return []
        bands = set()
        for name, parts in lines.items():
            col = columns[name]
            merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, col) if sheet.ctx.ops else None
            start, end = (merged.min_row, merged.max_row) if merged else (row, row)
            bands.add((start, end))
            if isinstance(sheet, ScanSheet):
                reads = sheet.visible_readings((start, col))
                if len(reads) < 2 or any(text.strip().splitlines() != parts for text in reads):
                    return []
        if len(bands) != 1:
            return []
        return [dict(zip(lines, values, strict=True)) for values in zip(*lines.values(), strict=True)]

    def header_columns(self, sheet: Sheet, first_item: int) -> dict[str, int]:
        """Bind risk and action labels before the first detail, never from a data value."""
        section = self.section(sheet, "PFMEA失效区")
        header = section.resolved.header_row
        _, columns = sheet_extent(sheet)
        labels: dict[int, str] = {}
        for row in range(max(1, header - 1), min(first_item, header + 3)):
            for column in range(1, columns + 1):
                value = sheet.ws.cell(row, column).value
                if value is not None and str(value).strip():
                    labels.setdefault(column, "")
                    labels[column] += " " + _norm(value)
        found: dict[str, int] = {}
        taken = next((column for column, text in sorted(labels.items()) if any(alias in text for alias in resources.HEADERS["采取的措施"])), None)
        results = next((column for column, text in sorted(labels.items()) if any(alias in text for alias in resources.HEADERS["措施结果"])), None)
        for column, text in sorted(labels.items()):
            after = (taken is not None and column > taken) or (results is not None and column >= results)
            ratings = {(_RATING_LABELS[role], after or phase) for label in text.split() if (role := _rating_role(label)) and (phase := _revised_rating(label)) is not None}
            if len(ratings) == 1:
                ((code, revised),) = ratings
                if revised or code in {"AP", "RPN"}:
                    found.setdefault(code + ("'" if revised else ""), column)
        captions = {(header, col): text for col, text in labels.items()}
        for _, fields in header_roles(captions, resources.ACTION_FIELDS, normalize=normalized_text_key, exclude=resources.EXCLUDED):
            for name in resources.ACTION_FIELDS:
                candidates = [col for col, roles in fields.items() if name in roles and (len(roles) == 1 or set(roles) <= set(_SHARED_ACTION))]
                if len(candidates) == 1:
                    found[name] = candidates[0]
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
        parsed = number(str(value).strip())
        return int(parsed) if parsed is not None and parsed == parsed.to_integral_value() else None

    def pfmea_characteristics(self, items: list[Item]) -> list[tuple[Item, set[str], set[str]]]:
        """(item, names, tolerances): the names a row gives in 功能/要求 and the specifications it writes."""
        out = []
        for item in items:
            names = {characteristic_name(item.values.get(key, "")) for key in ("功能", "要求")} - {""}
            tolerances = {tolerance(item.values.get(key, "")) for key in ("失效模式", "要求", "功能")} - {""}
            out.append((item, names, tolerances))
        return out

    def drawn_dimension(self, page: Any, bbox: Any, version: str) -> tuple[str | None, str | None, EvidenceSource]:
        """Pixels include overlays at this placement. A reused PDF image object need not show the same measurement."""
        import fitz

        fact, locator = read_dimension(page, fitz.Rect(bbox) + (-2, -2, 2, 2), version=version)
        text, name = dimension_text(fact), fact.name
        source = self.facts.reads.record(locator, " ".join(v for v in (name, text) if v) or "未能辨认", version, visual=True)
        return text, name, source

    def drawn_list_rows(self, item: Any) -> tuple[list[DrawnFeature], list[EvidenceSource]]:
        """Pictured characteristics and the marks without a corresponding picture.

        A mark is a short code under a “特殊特性符号” heading; its characteristic is the picture just left of it on the
        same line. A picture that cannot be read keeps an empty dimension, which stays open for a person."""
        import fitz

        path = str(item.file_url)
        version = version_of(item)
        found = []
        unpictured = []
        with fitz.open(path) as document:
            for page in document:
                blocks = printed_text_blocks(page)
                heads = [(block[0] - 15, block[2] + 15) for block in blocks if "特殊特性符号" in "".join(block[4].split())]
                pictures = page.get_image_info()
                if not heads:
                    continue
                view = PrintedPage(page)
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
                    symbol = self.facts.reads.record(native_pdf_locator(page, block[:4]), text, version)
                    if beside:
                        picture = max(beside, key=lambda entry: entry["bbox"][2])
                        shape = fitz.Rect(picture["bbox"])
                        # A caption is evidence only in this picture's own table cell.
                        cells = [fitz.Rect(c) for c in grid if fitz.Rect(c).contains(shape)]
                        native = None
                        if len(cells) == 1 and sum(cells[0].contains(fitz.Rect(p["bbox"])) for p in pictures) == 1:
                            caption = view.text(cells[0]).strip()
                            native = Place.at(caption, self.facts.reads.record(native_pdf_locator(page, cells[0]), caption, version))
                        found.append((page.number + 1, middle_y, Place.at(text, symbol), tuple(shape), native))
                    else:
                        unpictured.append(symbol)
            label = f"特殊特性清单“{original_name(item)}”"
            rows = []
            found.sort(key=lambda entry: (entry[0], entry[1]))
            for index, (page_number, _middle_y, mark, bbox, native) in enumerate(found):
                dimension, image_name, source = self.drawn_dimension(document[page_number - 1], bbox, version)
                name = native or image_name or ("" if native == image_name == "" else None)
                order = sum(1 for entry in found[: index + 1] if entry[0] == page_number)
                sources = tuple(s for s in (source, mark.source, native.source if native else None) if s is not None)
                rows.append(DrawnFeature(f"{label}第{page_number}页自上而下第{order}个图片特性（符号“{mark}”）", name, dimension, mark, sources))
        return rows, unpictured

    def item_dimensions(self, items: list[Item]) -> dict[int, list[tuple[str | None, str | None, EvidenceSource]] | None]:
        """Dimensions in each failure mode cell. An unlocated cell does not erase the other rows."""
        import fitz

        path = str(self.doc.path)
        if not path.lower().endswith(".pdf") or not items:
            return {}
        version = version_of(self.target)
        with fitz.open(path) as document:
            pictures = {page.number + 1: page.get_image_info() for page in document}
            out: dict[int, list[tuple[str | None, str | None, EvidenceSource]] | None] = {}
            for item in items:
                column = item.columns.get("失效模式")
                if column is None:
                    out[id(item)] = None
                    continue
                merged = item.sheet.ctx.ops.get_detailed_merge_info(item.sheet.ws, item.row, column)
                anchor = (merged.min_row, merged.min_col) if merged else (item.row, column)
                place = self.page_region(item.sheet, *anchor)
                if place is None:
                    out[id(item)] = None
                    continue
                page_number, box = place
                cell = fitz.Rect(box)
                dimensions = []
                for picture in pictures.get(page_number, []):
                    shape = fitz.Rect(picture["bbox"])
                    if abs(shape & cell) >= 0.5 * abs(shape) > 0:
                        dimensions.append(self.drawn_dimension(document[page_number - 1], shape, version))
                out[id(item)] = dimensions
        return out

    def with_drawn_rows(self, characteristics: list[Characteristic]) -> tuple[list[Characteristic], list[DrawnFeature]]:
        """(text rows, pictured rows): a PDF list whose marked rows came back without name and value is read again from its page."""
        drawn: list[DrawnFeature] = []
        kept = list(characteristics)
        for item in {entry.audit_id: entry for kind in _LISTS for entry in self.batch_files(kind)}.values():
            if not str(item.file_url).lower().endswith(".pdf"):
                continue
            blank = [row for row in kept if row.document_id == item.audit_id and not row.name and not row.spec]
            if not blank:
                continue
            pictured, unpictured = self.drawn_list_rows(item)
            if pictured:
                # Conversion can collapse multiple original rows. Keep unaccounted-for rows open rather than deleting them.
                if not unpictured and [row.mark for row in blank] == [row.mark for row in pictured]:
                    kept = [row for row in kept if row not in blank]
                drawn.extend(pictured)
        return kept, drawn

    def filter_own_pfds(self, ctx: RuleContext, pfds: list[AuditInput], own_part: str | None) -> tuple[list[AuditInput], list[tuple[AuditInput, str, tuple[EvidenceSource, ...]]], list[str]]:
        """Partition standalone submitted PFDs into eligible files, foreign-part mismatches, and ambiguous part readings."""
        if not own_part:
            return pfds, [], []
        from audit.checker_lib.uaes.special_characteristics import written_parts

        kept: list[AuditInput] = []
        mismatched: list[tuple[AuditInput, str, tuple[EvidenceSource, ...]]] = []
        gaps: list[str] = []
        for item in pfds:
            name = original_name(item)
            if str(item.file_url).lower().endswith(".pdf"):
                try:
                    identifiers = list(written_parts(item.file_url))
                except OSError:
                    kept.append(item)
                    continue
                if not identifiers:
                    kept.append(item)
                    continue
                parts = {value for value, _, _ in identifiers}
                if parts == {own_part}:
                    kept.append(item)
                elif own_part in parts or len(parts) > 1:
                    for _, site, raw in identifiers:
                        self.facts.reads.record(site, raw, version_of(item))
                    gaps.append(f"过程流程图《{name}》读到多个零件号（{'、'.join(sorted(parts))}），尚不能确认归属")
                else:
                    foreign = next(iter(parts))
                    peer_sources = tuple(self.facts.reads.record(site, raw, version_of(item)) for value, site, raw in identifiers if value == foreign)
                    mismatched.append((item, foreign, peer_sources))
                continue
            try:
                with self.reading(item, flowchart.PDF_SPECS, ("过程流程图",)):
                    sheets = Table(ctx).find_sheets("过程流程图")
                    if not sheets:
                        kept.append(item)
                        continue
                    sheet_parts: set[str] = set()
                    sites: list[tuple[str, EvidenceSource]] = []
                    for sheet in sheets:
                        try:
                            stop = sheet.section("流程区").resolved.header_row - 1
                        except ReadAbort:
                            stop = min(sheet.ws.max_row, 20)
                        if stop >= 1:
                            sheet_parts.update(self.header_parts(sheet, stop, sites=sites))
            except ReadAbort as stop:
                if not stop.unread:
                    raise
                gaps.append(f"过程流程图《{name}》：{stop.message}")
                continue
            if not sheet_parts or sheet_parts == {own_part}:
                kept.append(item)
            elif own_part in sheet_parts or len(sheet_parts) > 1:
                gaps.append(f"过程流程图《{name}》读到多个零件号（{'、'.join(sorted(sheet_parts))}），尚不能确认归属")
            else:
                foreign = next(iter(sheet_parts))
                peer_sources = tuple(src for num, src in sites if num == foreign)
                mismatched.append((item, foreign, peer_sources))
        return kept, mismatched, gaps

    def pfd_operations(self, ctx: RuleContext, pfds: list[AuditInput], *, sections: Mapping[str, set[str | int]] | None = None) -> tuple[list[tuple[str, str, str, str]], list[str], list[Exception]]:
        """(step, description, file, product characteristic) of every same-round PFD operation, and the PFDs not read.

        A flow chart table has a step column and an operation description column with the activity symbol lanes
        between them; a lane headed 搬运/运输 holds the transport activity."""
        from fitz import FileDataError

        operations, unread, errors = [], [], []
        if sections is not None:
            part = self.part_header(ctx).number
            project = self.project(self.sheets(ctx))
        for item in pfds:
            name = original_name(item)
            selected = sections[item.audit_id] if sections is not None else None
            if str(item.file_url).lower().endswith(".pdf"):
                try:
                    rows, gaps = self.pdf_flow_rows(item, pages=selected, part=part if selected is not None else None)
                except (FormInputError, FileDataError) as exc:
                    errors.append(exc)
                    continue
                operations.extend(rows)
                unread.extend(gaps)
                continue
            with self.reading(item, flowchart.PDF_SPECS, ("过程流程图",)):
                sheets = Table(ctx).find_sheets("过程流程图")
                if selected is not None:
                    sheets = [sheet for sheet in sheets if sheet.title in selected]
                    unread.extend(f"{name}／{title}未能核实流程图工序表" for title in sorted(selected - {sheet.title for sheet in sheets}, key=str))
                elif not sheets:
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
                    if selected is not None:
                        parts = self.header_parts(sheet, header - 1)
                        if (parts and parts != {part}) or other_project([project], [self.project([sheet])]):
                            unread.append(f"{name}／{sheet.title}的零件或项目与本件未能对应")
                            continue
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

    def pdf_flow_rows(self, item, *, pages=None, part=None):
        """Read independently located native tables, with one coverage report per unaccounted table/row."""
        import fitz

        from audit.checker_lib.uaes.special_characteristics import written_parts
        from audit.kinds import PpapDocumentType
        from audit.tools.locate import title_matcher

        rows, unread = [], []
        name = original_name(item)
        version = version_of(item)
        next_section = title_matcher((*PpapDocumentType.CONTROL_PLAN.iter_aliases(), *PpapDocumentType.PFMEA.iter_aliases())) if pages is not None else None
        try:
            content = Path(item.file_url).read_bytes()
            identifiers = list(written_parts(item.file_url)) if pages is not None else []
        except OSError as exc:
            raise FormInputError("cannot_read_related_original") from exc
        aliases = (("步骤", "工序号", "工序编号", "step"), ("过程描述", "工序描述", "processdescription", "operationdescription"), ("产品特性", "productcharacteristic"))
        with fitz.open(stream=content, filetype="pdf") as document:
            for page in document:
                if pages is not None and page.number + 1 not in pages:
                    continue
                where = f"{name}第{page.number + 1}页"
                # A separately titled section below the chart can repeat its process columns and even name a different part.
                blocks = printed_text_blocks(page)
                end = min((block[1] for block in blocks if next_section and next_section(block[4])), default=float("inf"))
                parts = set()
                for value, site, raw in identifiers:
                    if site["page"] == page.number + 1 and site["bbox"][3] <= end:
                        self.facts.reads.record(site, raw, version)
                        parts.add(value)
                if parts and parts != {part}:
                    unread.append(f"{where}的零件号与本件未能对应")
                    continue
                relevant = False
                for n, table in enumerate(page.find_tables().tables if blocks else (), 1):
                    loc = f"{where}表{n}"
                    if table.bbox[1] >= end:
                        continue
                    if table.bbox[3] > end:
                        unread.append(f"{loc}与另一标题重叠，需核实流程图工序范围")
                        continue
                    indices = None
                    candidate, body_seen = False, False
                    for row_number, (row, line) in enumerate(zip(printed_table(page, table), table.rows, strict=True), 1):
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
                        if any(line.cells[i] and row[i] is None for i in (a, b)):
                            unread.append(f"{loc}第{row_number}行的工序号或过程描述被遮挡")
                            continue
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
                        if c is not None and line.cells[c] and row[c] is None:
                            unread.append(f"{row_loc}的产品特性字段被遮挡")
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
                found = covered = False
                view = PrintedPage(page)
                for table in page.find_tables().tables if view.lines else ():
                    cells = printed_table(page, table)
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
                        row = cells[row_number - 1]
                        if any(row[col] is None for col in keys.values()):
                            covered = True
                            continue
                        values = {field: view.text(box).strip() for field, box in fields.items()}
                        identifiers = step_ids(values["工序号"])
                        if not identifiers or not values["功能"] or not substantive(values["失效模式"]):
                            continue
                        sources = {field: evidence_source(self.doc.file_version_id, native_pdf_locator(page, box), values[field]) for field, box in fields.items()}
                        item = PdfStepItem(page.number + 1, row_number, values, sources)
                        found = True
                        for step_id in identifiers:
                            rows.setdefault(step_id, []).append(item)
                if not found or covered:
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

    def _positional_parts(self, sheet, stop) -> Iterator[tuple[str, EvidenceSource]]:
        """A whole code of letters and digits to the right of an empty label."""
        _, cols = sheet_extent(sheet)
        for cell in sheet.scan_non_empty(row_min=1, row_max=stop, col_min=2, col_max=cols):
            value = str(cell.value() or "").strip()
            if not re.fullmatch(r"(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9]+", value):
                continue
            row, col = cell.row_index, cell.col_index
            merge = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, col)
            left = (merge.min_col if merge else col) - 1
            if str(self.raw(sheet, row, left) or "").strip():
                continue
            yield value, self.facts.cite(sheet, row, col)

    def part_header(self, ctx) -> PartHeader:
        stops = [(sheet, self.section(sheet, "PFMEA失效区").resolved.header_row - 1) for sheet in self.sheets(ctx)]
        sites: list[tuple[str, EvidenceSource]] = []
        for sheet, stop in stops:
            self.header_parts(sheet, stop, sites=sites)
        if not sites:
            sites.extend(site for sheet, stop in stops for site in self._positional_parts(sheet, stop))
        return PartHeader(tuple(sites))

    def part_sites(self, ctx) -> list[tuple[str, EvidenceSource]]:
        header = self.part_header(ctx)
        return list(header.candidates) if header.number else []

    @staticmethod
    def _list_groups(sheet, header, columns):
        """A repeated generic value or symbol heading belongs to its own name band."""
        fields = {k: v for k, v in columns.items() if k not in ("零件", "清单工序")}
        labels = {v.header_col: k for k, v in fields.items()}
        aliases = {k: tuple(map(_norm, sheet.ctx.resource.columns[k].aliases)) for k in fields}
        for cell in sheet.scan_non_empty(row_min=header, row_max=header, col_min=1, col_max=sheet.ws.max_column):
            text = _norm(cell.value())
            for key, words in aliases.items():
                if any(label_prefix_match(text, word) for word in words):
                    labels[cell.col_index] = key
                    break
        names = [pos for pos in sorted(labels) if labels[pos].endswith("名称")]
        groups = []
        for i, start in enumerate(names):
            left = start if i else 1
            right = names[i + 1] if i + 1 < len(names) else sheet.ws.max_column + 1
            process = labels[start] == "过程特性名称" or label_prefix_match(_norm(sheet.ws.cell(header, start).value), "过程特性")
            group = []
            for col, heading in labels.items():
                if not left <= col < right or (heading.startswith("过程") and not process):
                    continue
                key = heading
                if fields[heading].header_col != col:
                    key = f"{heading}@{col}"
                    columns[key] = replace(fields[heading], header_col=col)
                group.append((heading.removeprefix("过程"), key))
            groups.append(("process" if process else "product", group))
        return groups

    @staticmethod
    def _list_history(sheet, header):
        """A separate change log can print its labels above or below the dated entries."""
        fields = {name: tuple(map(_norm, resources.REVISION_FIELDS[name])) for name in ("内容", "日期", "版本")}
        cells = {(row, cell.column): _norm(cell.value) for row, written in sheet.written_rows() if row > header for cell in written}
        history = {}
        for row, cols in header_rows(cells, fields, require=fields.keys(), normalize=_norm):
            band = range(min(cols.values()), max(cols.values()) + 1)
            history[row] = band
            for step in (1, -1):
                line = row + step
                while all(cells.get((line, col)) for col in cols.values()) and _DATE.fullmatch(cells[line, cols["日期"]]):
                    history[line] = band
                    line += step
        return history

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
                    if other_project([project], [theirs]) or ("零件" not in columns and stated != {part}):
                        continue
                    groups = self._list_groups(sheet, header, columns)
                    if not groups:
                        unresolved.append(f"{label}未能定位产品或过程特性名称栏")
                        continue
                    history = self._list_history(sheet, header)
                    anchors = ("特性编号", *(key for _, group in groups for _, key in group))
                    positions = {col.header_col for col in columns.values()}
                    seen = set()
                    matched, rows = False, []
                    for row in section.rows_from(columns, row_anchors=anchors):
                        active = groups
                        if log := history.get(row.row_index):
                            active = [(role, group) for role, group in groups if not any(columns[key].header_col in log for _, key in group)]
                        if not active:
                            continue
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
                            if ids != {part}:
                                continue
                            owner_site = self.facts.cite(sheet, row.row_index, columns["零件"].header_col)
                        matched = True
                        operation = ""
                        if "清单工序" in columns:
                            cell = row.cell("清单工序")
                            operation = Place.of(str(cell.value or "").strip(), sheet, cell.row, cell.column)
                        for role, group in active:
                            fields = [(heading, row.cell(key)) for heading, key in group]
                            written = tuple((cell.row, cell.column) for _, cell in fields if _norm(cell.value))
                            if not written:
                                continue
                            # The same merged name may have independent marks or values on its subrows.
                            identity = (role, written, operation.cell[1:] if operation else None)
                            if identity in seen:
                                continue
                            seen.add(identity)
                            places = {heading: Place.of(str(cell.value if cell.value is not None else "").strip(), sheet, cell.row, cell.column) for heading, cell in fields}
                            name, spec, mark = places["特性名称"], places.get("特性值", ""), places.get("特性类别", "")
                            origin = ref(*name.cell[1:]) if len(groups) > 1 else ""
                            entry = Characteristic(item.audit_id, original_name(item), row.row_index, name, spec, mark, role, operation, owner_site, origin=origin)
                            if len(places) != len(group) or any(self._spans_roles(sheet, row.row_index, columns[key].header_col, positions) for _, key in group):
                                unresolved.append(f"{entry.where}特性跨栏，未能唯一确定名称、规格与符号的对应关系")
                                continue
                            rows.append(entry)
                    if not matched:
                        continue
                    # Same batch means same project; only two projects both written and different part them.
                    if not rows:
                        unresolved.append(f"{label}已确认同项目同物料，但未能读取该物料的特性行")
                    else:
                        definitions: dict[str, frozenset[str]] = {}
                        last, right = sheet_extent(sheet)
                        for cell in sheet.scan_non_empty(row_min=1, row_max=last, col_min=1, col_max=right):
                            if cell.col_index not in history.get(cell.row_index, ()) and (definition := local_classes(str(cell.value()))):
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
NATIVE_PAGES = read_tables(Rows, Rows.EXTRA_RESOURCE, Rows.DOCUMENT_MODULE.PDF_SPECS, pdf="pages")
