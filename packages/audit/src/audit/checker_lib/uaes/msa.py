"""Read measurement plans, reports, fields and their original positions."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from functools import cache, cached_property
from pathlib import Path
from typing import Any, Literal, NamedTuple

from documents.excel import ExcelLoadError
from documents.files.printed import printed_blocks
from documents.files.text_rows import pdf_page_text, scanned_pages
from documents.table.address import col_number, ref
from fitz import FileDataError

from audit.checker_lib.uaes.control_plan import PlanFacts, operation_owners
from audit.checker_lib.uaes.diagnostic_sites import drawing_rows, readable_text
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.identity import labelled_number, pair_identity, parts_in
from audit.checker_lib.uaes.resources import capability, combine, control_plan, pgqp1
from audit.checker_lib.uaes.resources import msa as resources
from audit.checker_lib.uaes.special_characteristics import number_label
from audit.checker_lib.uaes.table_read import TableRead, read_tables
from audit.checker_lib.uaes.tables import PLACEHOLDERS, filled_cells, required_section, sheet_extent
from audit.contracts import AuditInput, EvidenceSource
from audit.engine.rule_engine import ReadAbort, RuleContext, Sheet, Table
from audit.fact_questions import PROMPT_LIMIT, FactQuestion
from audit.models import ExcelCell, ExcelRange, FileSpan, Locator, ModelObservation
from audit.proofs import ReadFailure, ReadScope, UnreadGap
from audit.tools import survey
from audit.tools.audit_ir import Read, Unread
from audit.tools.batch import original_name, version_of
from audit.tools.compare import compact, inline_field_value
from audit.tools.quantity_ir import TextAt, parse_spec, parse_split_spec
from audit.tools.read import decimal_value, evidence_source
from audit.tools.row_fields import header_rows, split_unit_header
from audit.tools.scan_transcription import TRANSCRIBED, UNREADABLE, page_span
from audit.tools.text import CellReadings, CellState, read_cells

_MSA, _PGQP1, _CP, _LISTS = "测量系统分析评价", "E12", "控制计划", ("过程特殊特性清单", "T12")


# The placeholder list of MSA:1/MSA:2, compared after width folding, spaces removed and case folded.
_PLACEHOLDERS = PLACEHOLDERS | {"□", "■"}


# MSA:1: on core fields 1–4 these four are declared "not applicable" marks, not blanks.
_DECLARED_NA = {compact(word) for word in ("/", "N/A", "—", "无")}

# A plan heading naming a part number (not a scope or product-name column), compared compact.
_PART_NUMBER_HEADING = ("零件号", "零件编号", "件号", "partno", "partnumber", "productnumber")


_CORE_LABEL = {"零件号": "零件号/适用范围", "特性名称": "特性名称", "量具名称": "量具名称", "量具编号": "量具编号", "计划分析类型": "计划分析类型"}


_PLAN_END = ("编制", "审核", "批准", "签字", "签名", "备注")


_VARIABLE = {
    "卡尺": ("卡尺", "caliper", "v/c"),
    "千分尺": ("千分尺", "micrometer"),
    "高度规": ("高度规", "高度尺", "heightgauge"),
    "CMM": ("cmm", "三坐标"),
    "气动量仪": ("气动量仪", "气动测量仪", "气动"),
    "粗糙度仪": ("粗糙度仪", "粗糙度"),
    "百分表": ("百分表",),
    "千分表": ("千分表",),
    "投影仪": ("投影",),
    "轮廓仪": ("轮廓仪",),
    "圆度仪": ("圆度仪",),
}


_ATTRIBUTE = {"塞规": ("塞规", "p/g", "pluggauge"), "通止规": ("通止规",), "塞尺": ("塞尺",), "环规": ("环规",), "螺纹规": ("螺纹规",), "检具": ("综合检具", "检具")}


_HUMAN = ("人工", "目视", "目测", "visual", "感官")


_ACCEPT = ("可接受", "合格", "通过", "ok", "acceptable", "gaugeisok", "gageisok", "measurementsystemisacceptable", "good", "pass", "满足要求", "符合要求", "能接受", "可以接受", "canaccept")


_MARGINAL = ("marginal", "临界", "near", "conditional", "有条件接受", "有条件")


_CONCLUSION_LABEL = re.compile(r"^(结论|conclusion|conclude|判定|judgement|judgment)")


def _stores_percent(cell) -> bool:
    # A quoted or escaped percent sign is a literal suffix, not an Excel scale.
    return "%" in re.sub(r'"[^"]*"|\\.', "", cell.number_format)


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return " ".join(unicodedata.normalize("NFKC", str(value)).split())


def _c(value: Any) -> str:
    return compact(_text(value)).replace("＆", "&")


def _fmt(value: Decimal | None) -> str:
    return "无" if value is None else format(round(value, 4).normalize(), "f")


def gauge_families(name: str) -> dict[str, str]:
    """Keep the families and the spellings that identify each one in this measurement field."""
    words = _c(name)
    found: dict[str, str] = {}
    for table in (_VARIABLE, _ATTRIBUTE):
        for family, spellings in table.items():
            if spelling := next((word for word in spellings if word in words), None):
                found[family] = spelling
    if len(found) > 1:
        found.pop("检具", None)
    return found


def gauge_family(name: str) -> str | None:
    """A single gauge name must identify just one family."""
    found = gauge_families(name)
    return next(iter(found)) if len(found) == 1 else None


def measurement_techniques(cell: str) -> Iterator[tuple[str, dict[str, str]]]:
    """Keep ambiguous translations only as aliases of a gauge named in the same cell."""
    terms = {part: gauge_families(part) for part in re.split(r"[；;、+，,\n]", cell) if part.strip()}
    named = {family for families in terms.values() for family in families}
    for part, families in terms.items():
        if _c(part) == "projection" and "投影仪" in named:
            continue
        yield part, families


def attribute_instrument(name: str) -> bool:
    """PGQP1 asks for instruments. Manual inspection alone has no instrument."""
    words = _c(name)
    return "计数型" in words or any(term in words for spellings in _ATTRIBUTE.values() for term in spellings)


def gauge_kind(name: str) -> str:
    """counting, variable, mixed (written across both kinds: MSA:2 hands it to engineering) or unknown."""
    words = _c(name)
    counting = attribute_instrument(words) or any(term in words for term in _HUMAN)
    variable = any(spelling in words for spellings in _VARIABLE.values() for spelling in spellings)
    # "通止塞规" reads as a go/no-go gauge or as a combined fixture: written across kinds.
    if ("通止" in words and "通止规" not in words and "计数型" not in words) or "+" in words:
        return "mixed"
    if counting and variable:
        return "mixed"
    return "counting" if counting else "variable" if variable else "unknown"


def declared_kind(values: Iterable[str]) -> str:
    """counting or variable as the plan's own gauge-type column declares it (计数型/attribute, 计量型/variable); unknown
    when unwritten, unclear or conflicting. MSA:2 lists counting gauges with 「等」, so a gauge its list does not name
    is classed by what the plan declares."""
    kinds = set()
    for value in values:
        if UNREADABLE in value:
            return "unknown"
        words = _c(value)
        counting, variable = "计数" in words or "attribute" in words, "计量" in words or "variable" in words
        if counting != variable:
            kinds.add("counting" if counting else "variable")
        elif counting:
            return "unknown"
    return next(iter(kinds)) if len(kinds) == 1 else "unknown"


def _dimension(text: str) -> tuple[bool, Decimal, str] | None:
    # A single engineering value only. Geometric tolerance frames, callout IDs, lists,
    # and different units need their own readings, not a first-number comparison.
    m = re.fullmatch(r"(?:粗糙度)?(rzmax|[φ⌀ø]?)(\d+(?:\.\d+)?)(mm|[μu]m)?(±\d+(?:\.\d+)?|h\d+)?", text)
    if not m:
        return None
    roughness = m[1] == "rzmax"
    if (roughness and m[3] == "mm") or (not roughness and m[3] in ("um", "μm")):
        return None
    return roughness, Decimal(m[2]), m[4] or ""


def _spec_identity(value: str):
    # The same nominal (e.g. Ø34.22 and Φ34.220) can occur on distinct features.
    # Don't grant coverage twice just because two source cells spell it differently.
    text = _c(value)
    parsed = _dimension(text)
    return parsed[:2] if parsed else text


def _gauge_names(text: str) -> list[str]:
    """A written gauge name and, for a cell writing it in Chinese and then in English ("碰数仪 Height Gauge",
    "X光机/X-ray Machine"), each of the two: either names the same gauge."""
    plain = _text(text)
    match = re.fullmatch(r"(.*[\u4e00-\u9fff][^\s/／]*)(?:\s*[/／]\s*|\s+)([A-Za-z][A-Za-z0-9 .,&()/-]*)", plain)
    return [plain, match[1], match[2]] if match else [plain]


def _same_gauge(left: str, right: str) -> bool:
    for one in _gauge_names(left):
        for other in _gauge_names(right):
            a, b = _c(one), _c(other)
            if not a or not b:
                continue
            if a == b:
                return True
            fa, fb = gauge_family(one), gauge_family(other)
            if fa is not None and fa == fb:
                return True
    return False


_STUDY_FIELDS = {
    compact(label): role
    for role, labels in (
        ("appraiser", ("测量人员", "评价人员", "评价者", "Analysing staff", "Measure staff", "Appraiser")),
        ("sample", ("样本编号", "样本号", "Sample No.", "Sample Number")),
        ("study_date", ("测量日期", "分析日期", "Analysing date", "Measuring date", "日期", "Date")),
    )
    for label in labels
}


_GRR_TERMS = ("重复性和再现性", "重复性与再现性", "重复性及再现性", "repeatability", "r&r", "grr")
_KAPPA_REFERENCE = re.compile(r"[a-z]\*(?:ref|基准|标准)")


def planned_method(value: str) -> bool:
    """A method in an example, an exclusion or a pending choice is not a selection."""
    for words in re.split(r"[,;。]|(?<![不未])改用", _c(value)):
        if re.search(r"待定|未定|tbd|示例|例如|[不未](?:做|选|用|适|采|进行)|取消|非线性", words):
            continue
        if re.search(r"重复性[与和及]再现性|稳定性|偏倚|线性", words) or re.search(
            r"(?<![a-z])(?:(?:gau?ge)?g?r&r|grr|kappa|cgk|stability|bias|linearity|repeatability(?:and|&)reproducibility)(?![a-z])", words
        ):
            return True
    return False


class StudyLayout(ModelObservation):
    coverage: Literal["complete", "uncertain"]
    part_number: str
    appraiser_heading: str
    gauge_names: list[str]
    measured_features: list[str]


_STUDY_LAYOUT = (
    "检查完整工作表。有放大图时，它与全图是同一张表，以放大图核对身份栏与底部汇总区。"
    "逐字照录零件号值 part_number 和第一个评价者栏标题 appraiser_heading（保留标题文字，不能只填组号或人名）。"
    "从表头、表体、图形、备注中逐一摘录实际量具名称 gauge_names 和所判的具体特性或尺寸 measured_features。"
    "零件名、表单编号、分析方法、评价者、通用试验结果类别和统计量均不能替代这两种原文。没有写的文字字段填空串，列表填空数组。"
    "不需要抄录每次试验的数值。单元格列宽导致的常规结论套话、交叉统计表或辅助列文字局部截断（宿主已读取单元格完整原文）不影响完整度；"
    "只要看清研究对象的标识区、备注区及所有图形且未见多份研究即填 complete，标识区或图形遮挡、模糊、含混或有多份研究填 uncertain。"
)


@dataclass(frozen=True)
class GaugeIndex:
    field: Literal["Cg", "Cgk"]
    labels: tuple[EvidenceSource, ...]
    value: Read[str] | Unread | None  # None only for a label with no result.
    missing: tuple[EvidenceSource, ...] = ()


class GaugeBlock(NamedTuple):
    where: str
    indices: tuple[GaugeIndex, ...]
    ratings: tuple[Read[bool], ...] = ()


_INDEX_LIMIT = re.compile(r"cgk?(?:均)?(?:应|须)?(?:不低于|大于等于|>=?|≥|=|:)?([+-]?(?:\d+(?:\.\d+)?|\.\d+))(?![\d./-])")
_INDEX_RATING = {"是": True, "yes": True, "是yes": True, "ok": True, "合格": True, "否": False, "no": False, "否no": False, "ng": False, "不合格": False}


def _index_rating(text: str | None) -> bool | None:
    return _INDEX_RATING.get(_c(text).rstrip("。.!！"))


class ListedFeature(NamedTuple):
    where: str
    part: str
    name: str
    value: str
    gauge: str | None  # None requires the control plan. A blank in an existing column is a fact.


def _body_rows(grid: dict, header: int, end: int) -> Iterator[tuple[int, list[int]]]:
    """Written rows of one section, excluding its sign-off or legend."""
    written: dict[int, list[int]] = {}
    for row, column in grid:
        if header < row <= end:
            written.setdefault(row, []).append(column)
    for row in sorted(written):
        columns = sorted(written[row])
        if _c(grid[row, columns[0]]).startswith(_PLAN_END):
            break
        yield row, columns


@dataclass
class Report:
    """One analysis report (a GR&R report, a Kappa/attribute study or a Cg/Cgk sheet) of one MSA original."""

    kind: str  # GRR, Kappa, Attr (counting study without a Kappa value), Cgk
    item: Any
    where: str
    names: list[str] = field(default_factory=list)
    numbers: list[str] = field(default_factory=list)
    characteristic: str = ""
    studied: tuple[str, ...] = ()
    limits: tuple[str, ...] = ()
    subject_codes: frozenset[str] = frozenset()
    study_cells: tuple = ()
    mentions_grr: bool = False
    title: str = ""
    conclusions: list[str] = field(default_factory=list)
    place: Any = None
    # Separately anchored conclusion and metric evidence.
    result_cells: tuple = ()
    # Exact native operands, partitioned by role; not inferred by searching the assembled report text.
    observations: dict[str, list[tuple[Any, tuple | EvidenceSource]]] = field(default_factory=dict)
    identity_cells: tuple = ()
    parameter_sources: tuple[TextAt, ...] = ()
    limit_sources: tuple[TextAt, ...] = ()
    parameter_units: tuple[TextAt, ...] = ()
    limit_units: tuple[TextAt, ...] = ()
    supports: dict[str, list[str]] = field(default_factory=dict)
    pdf_evidence: list[EvidenceSource] = field(default_factory=list)
    # A Cg/Cgk record whose equipment area has a 编号 field left unwritten and that names no gauge number elsewhere.
    unnumbered: bool = False

    def observed(self, role: str, value: Any, cell: tuple) -> None:
        self.result_cells += (cell,)
        self.observations.setdefault(role, []).append((value, cell))

    @property
    def file(self) -> str:
        return original_name(self.item)

    @property
    def label(self) -> str:
        return f"《{self.file}》{self.where}"

    def named(self, gauge: str) -> bool:
        return any(_same_gauge(gauge, name) for name in self.names)

    def values(self, role: Literal["%GRR", "ndc", "Kappa", "overall"]) -> tuple[Decimal, ...]:
        return tuple(value for value, _source in self.observations.get(role, ()))

    @property
    def grrs(self) -> tuple[Decimal, ...]:
        return tuple(dict.fromkeys(self.values("%GRR")))

    @property
    def grr(self) -> Decimal | None:
        return max(self.grrs, default=None)

    @property
    def ndc(self) -> Decimal | None:
        return min(self.values("ndc"), default=None)

    @property
    def kappas(self) -> tuple[Decimal, ...]:
        return self.values("Kappa")

    @property
    def overall(self) -> tuple[Decimal, ...]:
        return self.values("overall")

    @property
    def has_kappa_components(self) -> bool:
        """One unnamed Kappa alone does not establish an individual appraiser's score."""
        return len(self.kappas) > 1 or bool(self.observations.get("kappa_comparison"))


@dataclass(frozen=True)
class PlanOperation:
    """Keep distinct operations separate even when their printed names repeat."""

    sheet: str
    anchor: int
    name: Place
    step: Place | None


@dataclass(frozen=True)
class LocatedMethod:
    owners: tuple[PlanOperation, ...]
    method: Place
    row: int
    fields: dict[str, Place]

    @property
    def positions(self) -> tuple[Place, ...]:
        return (self.method, *(place for op in self.owners for place in (op.name, op.step) if place is not None))


@dataclass(frozen=True)
class _PendingJoin:
    gap: UnreadGap
    possible: frozenset[str]


@dataclass(frozen=True)
class PlanScope:
    """Unseen lists can add rows. A pending join can only supply fields of existing rows."""

    unread: tuple[str, ...]
    tables: tuple[PlanTable, ...]

    @property
    def incomplete(self) -> bool:
        return bool(self.unread) or any(table.pending for table in self.tables)


@dataclass(frozen=True)
class PlanTable:
    item: Any
    where: str
    roles: frozenset[str]
    heading: ReadScope
    pending: tuple[_PendingJoin, ...]
    gauge_headings: tuple[EvidenceSource, ...]
    header_labelled: bool
    notes: tuple[str, ...]
    places: tuple[Place, ...]


@dataclass
class PlanRow:
    item: Any
    sheet: str
    row: int
    values: dict[str, str]
    place: Any = None
    fields: dict[str, Place] = field(default_factory=dict)
    part_sites: tuple[tuple[str, EvidenceSource], ...] = ()
    # The row as a supplier finds it: "第12行" on a spreadsheet, "第1页序号8" on a PDF page.
    where: str = ""
    part_open: bool = False

    @property
    def part_numbers(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(value for value, _ in self.part_sites))

    @property
    def part_number(self) -> str:
        numbers = self.part_numbers
        return numbers[0] if len(numbers) == 1 else ""

    @property
    def part_candidates(self) -> tuple[str, ...]:
        numbers = self.part_numbers
        return numbers if len(numbers) > 1 else ()

    @property
    def gauge(self) -> str:
        return self.values.get("量具名称", "")

    @property
    def instrument_number(self) -> str | None:
        written = self.values.get("量具编号", "")
        if not _c(written) or _c(written) in _PLACEHOLDERS | _DECLARED_NA or UNREADABLE in written:
            return None
        return _number_key(written)


@dataclass
class _Segment:
    """One gauge list heading, its rows and the start of its own header area."""

    ws: Any
    grid: dict
    header: int
    columns: dict[str, int]
    top: int
    rows: list[int]

    @property
    def headings(self) -> dict[int, str]:
        return {c: text for (r, c), text in self.grid.items() if r == self.header}

    def value(self, row: int, role: str) -> str:
        return self.grid.get((row, self.columns[role]), "") if role in self.columns else ""


_GaugeRow = tuple[_Segment, int]


@dataclass(frozen=True)
class _PartColumns:
    ids: tuple[int, ...]
    names: tuple[int, ...]
    possible_id: bool


@dataclass(frozen=True)
class _Joined:
    partner: list[_Segment]
    rows: list[tuple[_GaugeRow, _GaugeRow]]


@dataclass(frozen=True)
class _Separate:
    reason: str


def _continues(previous: _Segment, grid: dict, header: int, columns: dict[str, int]) -> dict[str, int] | None:
    """The columns of the list when a heading on the next page repeats the previous page's: the same heading cells, each
    with the same role, except a cell the transcription could not read on one of the pages (the other page's role
    holds for both), and serial numbers that go on where the previous page stopped. None when it is another table."""
    headings = {c: text for (r, c), text in grid.items() if r == header}
    if set(headings) != set(previous.headings):
        return None
    roles, earlier = {c: role for role, c in columns.items()}, {c: role for role, c in previous.columns.items()}
    merged = dict(earlier)
    for c in headings:
        if roles.get(c) == earlier.get(c):
            continue
        if UNREADABLE in previous.headings[c] and c in roles:
            merged[c] = roles[c]
        elif UNREADABLE not in headings[c]:
            return None
    if len(set(merged.values())) != len(merged):
        return None
    first = _c(grid.get((header + 1, columns["序号"]), "")) if "序号" in columns else ""
    last = _c(previous.value(previous.rows[-1], "序号")) if previous.rows else ""
    if first.isdigit() and last.isdigit() and int(first) != int(last) + 1:
        return None
    return {role: c for c, role in sorted(merged.items())}


def _number_key(value: str) -> str:
    """Compare supplied numbers literally, apart from layout spaces."""
    return "".join(_text(value).split())


def _serial_order(serial: str) -> tuple[int, str]:
    return (int(serial), "") if serial.isdigit() else (10**9, serial)


_PART_LABELS = "|".join(r"\s*".join(map(re.escape, label.replace(" ", ""))) for label in sorted(resources.PLAN_HEADER_PART_LABELS, key=len, reverse=True))
_HEADER_PART_ROLE = re.compile(rf"^[\s:：/／]*(?:(?:{_PART_LABELS})[\s.:：/／]*)+", re.IGNORECASE)


def header_part_value(text: str) -> str | None:
    """A bilingual label may precede the value. None means this line names another role."""
    match = _HEADER_PART_ROLE.match(text)
    return text[match.end() :].strip() if match else None


@dataclass(frozen=True)
class PlanMethod:
    """One characteristic row of a control plan and the measurement technique it writes."""

    file: str
    place: str  # "第3页" on a PDF original, the sheet and row on a spreadsheet
    line: str  # the first line of its specification (or characteristic) cell, as the supplier finds the row
    feature: str
    name_key: str
    spec_key: tuple[str, ...] | None
    technique: str
    cells: tuple = ()


def spec_tokens(text: Any) -> tuple[str, ...] | None:
    """A specification compared as written: the item number in front ("【7】"), an internal-control line below it,
    the envelope mark Ⓔ, spacing and how a number is written ("0.10", "+0.1") do not count; every other symbol and
    number does, in order. None when no number is written."""
    value = re.split(r"\n\s*(?:内控|内部控制|internal control)", str(text or ""), maxsplit=1, flags=re.I)[0]
    value = re.sub(r"^\s*(?:【\s*\d+\s*】|\[\s*\d+\s*\])", "", value.replace("Ⓔ", "").replace("ⓔ", ""))
    value = unicodedata.normalize("NFKC", value).casefold().replace("⌀", "φ").replace("ø", "φ").replace("+/-", "±").replace("−", "-")
    tokens = re.findall(r"[+-]?\d+(?:\.\d+)?|\S", value)
    if not any(re.search(r"\d", token) for token in tokens):
        return None
    return tuple(format(Decimal(token).normalize(), "f").lstrip("+") if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", token) else token for token in tokens)


_SUPPORT = {
    "客户批准": "approval",
    "客户认可": "approval",
    "整改说明": "correction",
    "整改措施": "correction",
    "公差带豁免说明": "waiver",
    "customer approval": "approval",
    "corrective action": "correction",
    "tolerance waiver": "waiver",
}


_SUPPORT = {compact(k): v for k, v in _SUPPORT.items()}


_RESULT = {"结论", "conclusion", "conclude", "判定", "judgement", "judgment"}


class _Conclusion(CellState):
    state: Literal["accept", "reject", "marginal", "unknown"]


class _Support(CellState):
    state: Literal["documented", "absent", "unknown"]


# The labels of an "MSA—Attribute Report" form, in rows of three above their values.
_ATTRIBUTE_FORM_LABELS = {compact(label) for label in ("Customer", "Gage Name", "Appraiser A", "Part Number", "Gage Number", "Appraiser B", "Part Name", "Gage Type", "Appraiser C")}


def literal_rating(text: str) -> str | None:
    """A whole standalone rating needs no model. Never match an embedded result word in prose.

    A result field may restate its acceptance threshold before the verdict ("%R&R<10%，测量系统可以接受！"); the
    verdict after that stated threshold is the rating."""
    words = compact(text).strip("。.!！")
    if stated := re.fullmatch(r"%?(?:grr|r&r|gr&r)[<＜≤]\d+(?:\.\d+)?%[,，;；]?(.+)", words):
        words = stated[1].strip("。.!！")
    if not words or words == "pending" or words in _PLACEHOLDERS:
        return "unknown"
    if words in _MARGINAL:
        return "marginal"
    if words in {"不合格", "不可接受", "不通过", "unacceptable", "fail", "failed", "reject", "rejected", "poor", "bad", "ng"}:
        return "reject"
    if (
        words in _ACCEPT
        or re.fullmatch(r"(?:该|本|此)?(?:测量系统|量具)(?:可接受|可以接受|能接受|合格|通过|满足要求|符合要求)", words)
        or re.fullmatch(r"(?:the)?(?:gage|gauge|measurementsystem)(?:is(?:acceptable|ok(?:touse)?)|canaccept(?:it)?|canbeaccepted)", words)
    ):
        return "accept"
    return None


def literal_support(role: str, value: str) -> str | None:
    word = compact(value)
    if not word or word in _DECLARED_NA or word in {"未批准", "未认可", "未豁免", "不批准", "不认可", "notapproved"}:
        return "absent"
    if word in _PLACEHOLDERS:
        return "unknown"
    if role == "approval" and re.fullmatch(r"(?:授权单|批准单)\s*[:：]?\s*[A-Za-z0-9]+(?:[-./][A-Za-z0-9]+)+", value):
        return "documented"
    return None


SupportRole = Literal["approval", "correction", "waiver"]
Statement = tuple[Literal["conclusion"] | SupportRole, str]


def read_statements(requests: Iterable[Statement]) -> CellReadings:
    """Only transcribe the exact fields requested by the metric obligations."""
    candidates: dict[tuple[str, str], type[CellState]] = {}
    for role, value in requests:
        if role == "conclusion":
            if literal_rating(value) is None:
                candidates[role, value] = _Conclusion
        elif literal_support(role, value) is None:
            candidates[role, value] = _Support
    return read_cells(
        "uaes_msa_statements",
        candidates,
        instructions="各字段独立，不串用。conclusion 只读本次研究结论栏的最终表态：accept 无条件可接受，reject 明确不接受，marginal 明确临界或有条件接受。"
        "前次结果、示例、假设或待批不代表当前表态。注意否定的对象，冲突或无法区分时 unknown。approval 指客户确已批准，correction 指有具体整改说明（不要求已完成），"
        "waiver 指明确写明的公差带豁免。documented 表示本次该材料明确载明；absent 表示明确没有；只有申请、条件、历史信息或不确定则 unknown。",
    )


def support(report: Report, facts: CellReadings, *roles: str) -> str:
    outcomes = []
    for role in roles:
        values = {literal_support(role, value) or facts.get((role, value), "unknown") for value in report.supports.get(role, [])}
        if values:
            state = next(iter(values)) if len(values) == 1 else "unknown"
            outcomes.append("unknown" if isinstance(state, ReadFailure) else state)
    if "documented" in outcomes:
        return "documented"
    if "unknown" in outcomes or (len(outcomes) < len(roles) and str(report.item.file_url).lower().endswith(".pdf")):
        return "unknown"
    return "absent"


FORMATS = frozenset({".pdf", ".xlsx", ".xlsm", ".xls"})


class MsaFacts(TableRead):
    """One scoped read of a measurement suite; no business verdicts are produced here."""

    section = staticmethod(required_section)

    def named(self, location: str) -> str:
        return self.facts.named(location)

    def open_item(self, item: AuditInput, document: Any, *, allow_empty_pdf: bool = False):
        return self.facts.reading(item, document.PDF_SPECS, tuple(sheet.canonical_name for sheet in document.DOCUMENT[0]), allow_empty_pdf=allow_empty_pdf)

    def pdf_mentions(self, *words: str) -> bool:
        if self.doc.path.suffix.lower() != ".pdf":
            return False
        text = compact("".join(pdf_page_text(self.readable_path())))
        return any(compact(word) in text for word in words)

    def cite_report(self, report: Report) -> None:
        for cell in (*report.identity_cells, *report.study_cells, *report.result_cells):
            self.cite(*cell)
        self.facts.reads.include(report.pdf_evidence)

    @cached_property
    def feature_places(self) -> dict[tuple[str, str, str, str], list[tuple[Place, ...]]]:
        """One binding per original row. Two sheets can carry the same row number and values."""
        return {}

    def observation_sources(self, report: Report, role: str, values: Iterable[Any]) -> tuple[tuple[Any, EvidenceSource, bool], ...]:
        """Each original operand, with the Excel percentage scale used when reading it."""
        selected = set(values)
        result = []
        for value, place in report.observations.get(role, ()):
            if value not in selected:
                continue
            if isinstance(place, EvidenceSource):
                result.append((value, place, False))
            else:
                sheet, row, column = place
                try:
                    source = self.facts.cite(sheet, row, column)
                except ReadAbort as stop:
                    if stop.status != "UNABLE":
                        raise
                    return ()
                result.append((value, source, role == "%GRR" and _stores_percent(sheet.cell(row, column))))
        return tuple(result)

    def cited_observations(self, report: Report, role: str, values: Iterable[Any]) -> tuple[EvidenceSource, ...]:
        return tuple(source for _value, source, _percent in self.observation_sources(report, role, values))

    def located_fields(self, row: PlanRow, *roles: str) -> tuple[EvidenceSource, ...]:
        """A returned location must be a field the reader actually bound, never a default column."""
        return self.place_sources(row.fields[role] for role in roles if role in row.fields)

    def feature_witness(self, where: str, name: str, mark: str, gauge: str) -> tuple[EvidenceSource, ...]:
        """Cite the characteristic and the source of its gauge together."""
        refs = self.feature_places.get((where, name, mark, gauge), ())
        if len(refs) != 1:
            return ()
        return self.place_sources(refs[0])

    def plan_part_sites(self, ctx: RuleContext) -> list[tuple[str, EvidenceSource]]:
        """The part numbers this file's plan rows write (what its own clauses take as each row's 零件号) with their cells:
        what another document says this file writes."""
        return list(dict.fromkeys(site for row in self.plans(ctx, self.target)[0] for site in row.part_sites))

    def column_values(self, item: AuditInput, layout: Any, sheet_name: str, section_name: str, column: str) -> list[tuple[str, Place]]:
        """Read this labelled table column, possibly spanning several sheets: each written value with the cell it is in."""
        values: list[tuple[str, Place]] = []
        with self.open_item(item, layout) as ctx:
            for sheet in Table(ctx).find_sheets(sheet_name):
                try:
                    section = self.section(sheet, section_name)
                    for row in section.rows(column):
                        if text := _text(row.value(column)):
                            values.append((text, Place.of(f"“{sheet.title}”第{row.row_index}行", sheet, row.row_index, row.columns[column].header_col)))
                except ReadAbort as stop:
                    if not stop.unread:
                        raise
                    self.facts.unread_section(item, sheet, section_name)
        return values

    def question(self, field: str, prompt: str, *cells: Any, span: bool = False, merge_scope: Literal["clause", "file", "batch"] = "clause") -> FactQuestion | None:
        """A plain question for the SQE, at the first of ``cells`` (sheet, row, column) or source this file's facts can
        cite; at the whole file when none can be. With ``span``, at the range covering every one of ``cells`` on that
        first cell's sheet: a question about several cells points at all of them (one place per question). None when
        the question is longer than an SQE is asked (the conclusion stands without it)."""
        if len(prompt) > PROMPT_LIMIT:
            return None
        version = self.doc.file_version_id
        found: list[Locator] = []
        for cell in cells:
            try:
                source = cell if isinstance(cell, EvidenceSource) else self.facts.cite(*cell)
            except ReadAbort as stop:
                if stop.status != "UNABLE":
                    raise
                continue
            if source.file_version_id == version:
                found.append(source.locator)
                if not span:
                    break
        first = found[0] if found else FileSpan()
        if span and isinstance(first, ExcelCell):
            cells_here = [re.fullmatch(r"([A-Z]+)(\d+)", loc.cell) for loc in found if isinstance(loc, ExcelCell) and loc.sheet == first.sheet]
            if len(cells_here) > 1 and all(cells_here):
                rows, columns = [int(m.group(2)) for m in cells_here if m], [col_number(m.group(1)) for m in cells_here if m]
                first = ExcelRange(sheet=first.sheet, start=ref(min(rows), min(columns)), end=ref(max(rows), max(columns)))
        return FactQuestion(file_version_id=version, field=field, prompt=prompt, answer_type="text", locator=first, merge_scope=merge_scope)

    def report_sources(self, report: Report) -> tuple[EvidenceSource, ...]:
        """The cells that say what a report is and what it concluded (``cite_report``), as sources."""
        found: list[EvidenceSource] = []
        for cell in (*report.identity_cells, *report.result_cells):
            try:
                source = cell if isinstance(cell, EvidenceSource) else self.facts.cite(*cell)
            except ReadAbort as stop:
                if stop.status != "UNABLE":
                    raise
                continue
            if source not in found:
                found.append(source)
        sources = (*found, *(source for source in report.pdf_evidence if source not in found))
        # What a point cites is published evidence of this clause, as ``cite_report`` makes it.
        self.facts.reads.include(sources)
        return sources

    def place_sources(self, places: Iterable[Place]) -> tuple[EvidenceSource, ...]:
        """The cells these places name, each once; a place that cannot be cited is left out."""
        found: list[EvidenceSource] = []
        for place in places:
            try:
                source = place.source or (self.facts.cite(*place.cell) if place.cell is not None else None)
            except ReadAbort as stop:
                if stop.status != "UNABLE":
                    raise
                continue
            if source is not None and source not in found:
                found.append(source)
        self.facts.reads.include(found)
        return tuple(found)

    def operation_rows(self, item: AuditInput) -> tuple[int, list[LocatedMethod], Place | None]:
        """Bind the plan part, operation boundaries and measurement fields in one reading of the same original."""
        section_name, owner, method = "控制计划区", "工序名称", "评价测量技术"
        detail = ("CP特殊特性", "CP产品特性", "CP过程特性", "CP规格公差")
        observed: list[LocatedMethod] = []
        count = 0
        part = None
        with self.open_item(item, control_plan) as ctx:
            for sheet in Table(ctx).find_sheets("控制计划"):
                try:
                    section = sheet.section(section_name)
                    columns = section.columns(method, optional=(owner, "CP工序号", *detail))
                    rows = list(section.rows_from(columns))
                except ReadAbort as stop:
                    if stop.failed:
                        raise
                    self.facts.unread_section(item, sheet, section_name)
                    continue
                if not rows:
                    continue
                count += len(rows)
                if owner not in columns:
                    self.facts.unread_section(item, sheet, owner)
                    continue
                owner_col = columns[owner].header_col
                anchor_rows: dict[int, tuple[int, ...]] = {}
                owners = operation_owners(sheet, owner_col, range(rows[0].row_index, rows[-1].row_index + 1), set(), anchors=anchor_rows)
                operations: dict[int, PlanOperation] = {}
                for row in rows:
                    idx = row.row_index
                    for anchor, name in zip(anchor_rows[idx], owners[idx], strict=True):
                        if anchor in operations:
                            continue
                        step = None
                        if "CP工序号" in columns:
                            col = columns["CP工序号"].header_col
                            if value := _text(sheet.cell(anchor, col).value()):
                                step = Place.of(value, sheet, anchor, col)
                        operations[anchor] = PlanOperation(sheet.title, anchor, Place.of(name, sheet, anchor, owner_col), step)
                    observed.append(
                        LocatedMethod(
                            tuple(operations[anchor] for anchor in anchor_rows[idx]),
                            Place.of(_text(row.value(method)), sheet, idx, columns[method].header_col),
                            idx,
                            {role: Place.of(value, sheet, idx, columns[role].header_col) for role in detail if role in columns and (value := _text(row.value(role)))},
                        )
                    )
            reader = PlanFacts(self.doc, self.batch, self.facts)
            try:
                number = reader.part_number(ctx)
                # When a plan has no human inspection the part is not an operand; defer locating its PDF cell.
                part = next((Place.of(number, *place.cell) for place in reader.part_places if place.cell), None)
            except ReadAbort as stop:
                if stop.failed:
                    raise
        return count, observed, part

    def grid(self, ctx: RuleContext, ws: Any) -> dict[tuple[int, int], str]:
        """Every written cell of a sheet as text. A formula error elsewhere on the sheet (a scratch area) is plain text
        here, not an unreadable fact of the clause; the cells a basis relies on are cited on their own."""
        return {(cell.row_index, cell.col_index): text for cell in filled_cells(Sheet(ctx, ws)) if (text := _text(ws.cell(cell.row_index, cell.col_index).value))}

    @staticmethod
    def label_cells(grid: dict, aliases: tuple[str, ...]) -> list[tuple[int, int, str]]:
        """Values written right of each label cell, or after "label:" in the same cell (the reader's rule, on raw text)."""
        wanted = {compact(alias) for alias in aliases}
        values = []
        for (row, column), text in sorted(grid.items()):
            if compact(text) in wanted:
                found = next((c for c in range(column + 1, column + 9) if grid.get((row, c))), None)
                if found is not None:
                    values.append((row, found, grid[(row, found)]))
                continue
            match = re.match(r"\s*(.+?)\s*[:：]\s*(.+)", text, re.S)
            if match and compact(match.group(1)) in wanted:
                values.append((row, column, match.group(2).strip()))
        return values

    @staticmethod
    def area_key(text: str) -> str:
        return compact(text).replace(":", "")

    @classmethod
    def area_label_cells(cls, grid: dict, *, blank: bool = False) -> list[tuple[tuple[int, int, str], str]]:
        """((row, column, value), field) of each label that counts only inside its own area of the record: the value
        right of it, before the next area's column, and its field ("gauge", "number", "part" or "name"). A label outside
        that area, or under no area heading, is not read. With `blank`, a label with nothing written in its area is
        returned too, as (row, label column, "")."""
        heads = {key: area for area, words in resources.REPORT_AREAS.items() for key in map(compact, words)}
        fields = (
            ("gauge", "equipment", resources.EQUIPMENT_GAUGE_NAME),
            ("number", "equipment", resources.EQUIPMENT_GAUGE_NUMBER),
            ("part", "characteristic", resources.CGK_CHARACTERISTIC_PART_NUMBER),
            ("name", "characteristic", resources.CHARACTERISTIC_PART_NAME),
        )
        starts = sorted({c for (_r, c), text in grid.items() if any(compact(text).startswith(head) for head in heads)})
        found = []
        for (row, column), text in sorted(grid.items()):
            key = cls.area_key(text)
            hit = next(((field, area) for field, area, labels in fields if key in {cls.area_key(label) for label in labels}), None)
            if hit is None:
                continue
            above = (compact(grid.get((r, column), "")) for r in range(row - 1, 0, -1))
            area = next((heads[head] for text_above in above for head in heads if text_above.startswith(head)), None)
            # The cell right of an empty field is the next area's label ("编号:" | "名称: Designation:"), never its value.
            bound = min(next((start for start in starts if start > column), column + 9), column + 9)
            value = next((c for c in range(column + 1, bound) if grid.get((row, c))), None)
            if area == hit[1] and value is not None:
                found.append(((row, value, grid[(row, value)]), hit[0]))
            elif area == hit[1] and blank:
                found.append(((row, column, ""), hit[0]))
        return found

    @classmethod
    def glabel(cls, grid: dict, aliases: tuple[str, ...]) -> list[str]:
        return [value for _, _, value in cls.label_cells(grid, aliases)]

    @staticmethod
    def right(grid: dict, row: int, column: int, gap: int = 3) -> list[tuple[int, str]]:
        """Values right of a label in its row, up to the first run of more than `gap` empty columns."""
        values, empty, col = [], 0, column + 1
        last = max((c for r, c in grid if r == row), default=column)
        while col <= last and empty <= gap:
            text = grid.get((row, col))
            if text:
                values.append((col, text))
                empty = 0
            else:
                empty += 1
            col += 1
        return values

    def mine(self, item: Any) -> bool:
        return item is self.target or getattr(item, "audit_id", None) == self.target.audit_id

    def suite(self) -> list[Any]:
        """This file and the same-round MSA originals, in file order (by the uploaded file name)."""
        return sorted([self.target, *self.batch_files(_MSA)], key=lambda item: original_name(item))

    def workbook_of(self, ctx: RuleContext, item: Any, *, allow_empty_pdf: bool = False):
        """The workbook of `item` read under the MSA resource; this file's own workbook for itself."""
        if self.mine(item):
            from contextlib import nullcontext

            return nullcontext(ctx)
        return self.open_item(item, resources, allow_empty_pdf=allow_empty_pdf)

    def _heading_readings(self, ws: Any, row: int, labels: dict[int, str]) -> dict[int, tuple[str, str]]:
        column = next((c for c, text in labels.items() if UNREADABLE in text), None)
        if column is None or not (page := self.facts.page_of(ws, row, column)):
            return {}
        scan = self.facts.transcribed_page(self.scope.version_for_worksheet(ws), page)
        return scan.disputed_headings(labels) if scan else {}

    def list_headers(self, ws: Any, grid: dict, uncertain: dict[tuple[Any, int], int] | None = None) -> list[tuple[int, dict[str, int]]]:
        """Only the heading directly after a gauge name can use a bare 编号 as the gauge number."""
        disputed = {row for (row, _), text in grid.items() if UNREADABLE in text}

        @cache
        def readings(row: int) -> dict[int, tuple[str, str]]:
            return self._heading_readings(ws, row, {c: value for (r, c), value in grid.items() if r == row}) if row in disputed else {}

        found = []
        headers = header_rows(grid, resources.PLAN_COLUMNS, require=(), exact=("序号",), exclude={"量具名称": ("编号", "代码")}, normalize=_c, alternatives=readings if disputed else None)
        for row, columns in headers:
            # A label followed by an unread report value is not a table heading.
            if uncertain is not None and len(columns) >= 2 and len({"量具名称", "特性名称"}.intersection(columns)) == 1:
                for (r, col), text in grid.items():
                    if r == row and col not in columns.values() and UNREADABLE in text:
                        uncertain[ws, row] = col
                        break
            if "量具名称" not in columns:
                continue
            if "量具编号" not in columns:
                after = min((c for r, c in grid if r == row and c > columns["量具名称"]), default=None)
                if after is not None and after not in columns.values():
                    labels = readings(row).get(after, (grid[row, after],))
                    if all(_c(label).replace("/", "") in resources.GAUGE_NUMBER_BESIDE_NAME for label in labels):
                        columns = {**columns, "量具编号": after}
            found.append((row, columns))
        return found

    def reports_of(self, ctx: RuleContext, item: Any) -> list[Report]:
        cache = self.__dict__.setdefault("_reports_cache", {})
        key = getattr(item, "audit_id", id(item))
        if key not in cache:
            if str(item.file_url).lower().endswith(".pdf"):
                cache[key] = self.pdf_reports(item)
            else:
                found = []
                with self.workbook_of(ctx, item):
                    for ws in ctx.workbook.worksheets if ctx.workbook is not None else ():
                        report = self.sheet_report(ctx, item, ws)
                        if report is not None:
                            found.append(report)
                cache[key] = found
        return cache[key]

    def all_reports(self, ctx: RuleContext) -> list[Report]:
        return [report for item in self.suite() for report in self.reports_of(ctx, item)]

    def study_layout(self, report: Report) -> tuple[StudyLayout, EvidenceSource, EvidenceSource] | None:
        """Re-read the whole original once, even when several features depend on the same study."""
        version = version_of(report.item)
        cache = self.__dict__.setdefault("_study_layouts", {})
        if version in cache:
            return cache[version]
        if not survey.enabled(StudyLayout) or not report.identity_cells or self.facts.coverage_gap(report.item):
            return None
        doc, _ = self.facts.originals[version]
        ws = report.identity_cells[0][0]
        # An additional sheet may identify the studied feature. A single view cannot rule it out.
        if doc.path.suffix.lower() not in {".xls", ".xlsx", ".xlsm"} or len(ws.parent.sheetnames) != 1 or ws.sheet_state != "visible":
            return None
        extent = sheet_extent(Sheet(self.scope, ws))
        if drawing_rows(doc, ws.title, *extent) is None or not readable_text(doc, ws.title, 1, extent[0]):
            return None
        grid = self.grid(self.scope, ws)
        if any(UNREADABLE in value or gauge_family(value) for value in (ws.title, *grid.values())):
            return None
        labels = ("评价者", "评价人", "评估人", "appraiser")
        headings = {cell: _c(value) for cell, value in grid.items() if any(label in _c(value) for label in labels)}
        if not headings:
            return None
        # Numeric trial grids can make the identifying fields illegible at sheet scale.
        # Keep the full view and enlarge the part and appraiser fields together.
        top_headings = [row for row, _col in headings if row <= 25] or [min(headings)[0]]
        bottom = max(*top_headings, *(row for _ws, row, _col in report.identity_cells)) + 1
        zooms: list[str] = []
        if bottom * 2 < extent[0]:
            right = max(col for row, col in grid if row <= bottom)
            right = max([right, *(merged.max_col for merged in ws.merged_cells.ranges if merged.min_row <= bottom)])
            zooms.append(f"A1:{ref(bottom, right)}")
            footer_rows = sorted({row for (row, _col), val in grid.items() if row > bottom and len(re.sub(r"[\d.\-+%\s]+", "", val)) >= 2})
            if footer_rows and footer_rows[0] > bottom + 10:
                f_min, f_max = footer_rows[0], max([footer_rows[-1], *(merged.max_row for merged in ws.merged_cells.ranges if merged.min_row >= footer_rows[0])])
                f_right = max([*(col for row, col in grid if f_min <= row <= f_max), *(merged.max_col for merged in ws.merged_cells.ranges if merged.min_row >= f_min)])
                if f_max - f_min + 1 > 36:
                    mid = (f_min + f_max) // 2
                    zooms.append(f"A{f_min}:{ref(mid, f_right)}")
                    zooms.append(f"A{mid + 1}:{ref(f_max, f_right)}")
                else:
                    zooms.append(f"A{f_min}:{ref(f_max, f_right)}")
        cache[version] = None
        reading = survey.read_sheet(doc, ws.title, f"A1:{ref(*extent)}", _STUDY_LAYOUT, StudyLayout, detail=zooms or None)
        if reading is None:
            return None
        layout, frame = reading
        heading = _c(layout.appraiser_heading)
        if any(label in heading for label in labels):
            for (row, column), value in headings.items():
                if heading in value:
                    self.facts.reads.include((frame,))
                    cache[version] = layout, frame, self.facts.cite(ws, row, column)
                    break
        return cache[version]

    def suite_plan(self, ctx: RuleContext) -> tuple[list[PlanRow], Any, PlanScope]:
        """All plan rows, their main file, and the original tables including those without rows."""
        rows: list[PlanRow] = []
        tables: list[PlanTable] = []
        unread: list[str] = []
        suite = self.suite()
        for item in suite:
            places: list[str] = []
            found, listed = self.plans(ctx, item, unread=places)
            if places or self.unread_pages(item):
                unread.append(original_name(item))
            rows.extend(found)
            tables.extend(listed)
        main = tables[0].item if tables else suite[0]
        return rows, main, PlanScope(tuple(unread), tuple(tables))

    def file_gauges(self, ctx: RuleContext, item: Any, void: Callable[[Report], bool] | None = None) -> list[str]:
        """The gauges a suite file is about: those its reports name, then the one its file name names. A file whose
        every report is `void` is about no gauge."""
        reports = self.reports_of(ctx, item)
        kept = [report for report in reports if not (void and void(report))]
        if reports and not kept:
            return []
        found = [gauge_family(name) or _c(name) for report in kept for name in report.names]
        if family := gauge_family(Path(original_name(item)).stem):
            found.append(family)
        return list(dict.fromkeys(found))

    def gauge_file(self, ctx: RuleContext, key: str, wanted: str, main: Any, void: Callable[[Report], bool] | None = None) -> Any:
        """The file a gauge's defect belongs to (MSA:2: the file of that gauge): a file with a report of the wanted
        kind naming it, else a file with any report naming it, else a file named after it, else the suite's main file.
        A `void` report counts as absent."""
        suite = self.suite()
        named = lambda report: any((gauge_family(name) or _c(name)) == key for name in report.names) and not (void and void(report))  # noqa: E731
        for test in (
            lambda item: any(report.kind == wanted and named(report) for report in self.reports_of(ctx, item)),
            lambda item: any(named(report) for report in self.reports_of(ctx, item)),
            lambda item: key in self.file_gauges(ctx, item, void),
        ):
            if hit := next((item for item in suite if test(item)), None):
                return hit
        return main

    def pgqp1_rows(self, ctx: RuleContext, item: Any, *, exact_part: bool = False) -> tuple[list[tuple[int, str, str, str]], set[str], bool]:
        """((row, item, SC value, equipment) of the important-characteristic list, part numbers, whether a PGQP1 sheet exists)."""
        rows: list[tuple[int, str, str, str]] = []
        parts: set[str] = set()
        sheets = False
        with self.open_item(item, pgqp1, allow_empty_pdf=True):
            if ctx.workbook is None:
                return rows, parts, sheets
            for sheet in Table(ctx).find_sheets("PGQP1"):
                sheets = True
                identity = []
                for r, c, value in self.label_cells(self.grid(ctx, sheet.ws), capability.PGQP1_PART):
                    if _c(value) not in _PLACEHOLDERS:
                        parts.add(value.strip() if exact_part else _c(value).upper())
                        identity.append(Place.of(value, sheet.ws, r, c))
                for row in pgqp1.characteristic_rows(self.section(sheet, "重要特性区")):
                    name, special, gauge = _text(row.value("特性项目")), _text(row.value("特殊特性")), _text(row.value("测量设备"))
                    if name or special or gauge:
                        rows.append((row.row_index, name, special, gauge))
                        where = f"PGQP1第{row.row_index}行"
                        places = tuple(Place.of(where, sheet.ws, row.row_index, row.columns[col].header_col) for col in ("特性项目", "特殊特性", "测量设备"))
                        self.feature_places.setdefault((where, name, special, gauge), []).append((*identity, *places))
        return rows, parts, sheets

    def _index_value(self, ws: Any, row: int, col: int, field: Literal["Cg", "Cgk"], labels: tuple[EvidenceSource, ...], owner: int | None = None) -> GaugeIndex:
        cell = ws.cell(row, col)
        if not _text(cell.value) or cell.data_type == "e":
            missing = () if self.doc.path.suffix.lower() == ".pdf" else tuple(self.facts.cite(ws, row, c) for c in (owner, col) if c)
            return GaugeIndex(field, labels, None, missing)
        source = self.facts.cite(ws, row, col)
        return GaugeIndex(field, labels, Read(source.excerpt, source))

    def _gauge_index(self, ctx: RuleContext, ws: Any, grid: dict, start_row: int, row: int, column: int, field: Literal["Cg", "Cgk"]) -> tuple[GaugeIndex, int]:
        """A result can follow its own label or occupy the neighbouring value cell."""
        labels = tuple(self.facts.cite(ws, r, column) for r in range(start_row, row + 1))
        label = labels[-1]
        expected = _c(field) if start_row == row else _c(field)[1:]
        name = re.split(r"[:：=]", label.excerpt, maxsplit=1)[0].strip()
        inline = inline_field_value(label.excerpt, name) if _c(name) == expected else None
        if inline:
            return GaugeIndex(field, labels, Read(inline, label, inline_label=name)), column
        if _c(label.excerpt) not in {expected, expected + "="}:
            return GaugeIndex(field, labels, Unread("无法从原标签定位指数值", label)), column
        merged = ctx.ops.get_detailed_merge_info(ws, row, column)
        start = (merged.max_col if merged else column) + 1
        # A separate equals sign can bridge spacer columns. With no such
        # marker a blank value cell cannot borrow a neighbouring study's value.
        following = self.right(grid, row, start - 1)
        if following and _c(following[0][1]) == "=":
            following = following[1:]
        elif following and following[0][0] != start:
            if decimal_value(following[0][1]) is not None:
                return GaugeIndex(field, labels, Unread("空格后的数值未能对应到本指数", label)), column
            following = []
        if not following:
            return GaugeIndex(field, labels, None), column
        col, _ = following[0]
        return self._index_value(ws, row, col, field, labels), col

    def _index_ratings(self, ws: Any, grid: dict, row: int, column: int, end: int) -> Iterator[Read[bool]]:
        """A literal rating or the marked option. A printed list of unmarked options proves neither."""
        # A horizontal form prints the result just after the pair. A vertical form may instead
        # put a named rating field on the next line, aligned with the index labels.
        word = _c(grid.get((row, end + 1)))
        if (rating := _index_rating(word)) is not None:
            if _index_rating(grid.get((row, end + 2))) is None:
                yield Read(rating, self.facts.cite(ws, row, end + 1))
            return
        if re.split(r"[:=]", word, maxsplit=1)[0] in {"判定", "是否合适"}:
            column = end + 1
        else:
            word = _c(grid.get((row + 1, column)))
            if re.split(r"[:=]", word, maxsplit=1)[0] not in {"判定", "是否合适"} or self.facts.page_of(ws, row + 1, column) != self.facts.page_of(ws, row, end):
                return
            row += 1
        label = self.facts.cite(ws, row, column)
        if (rating := _index_rating(re.split(r"[:=]", word)[-1])) is not None:
            yield Read(rating, label)
            return
        marks = self.right(grid, row, column, gap=8)
        if len(marks) == 1 and (rating := _index_rating(marks[0][1])) is not None:
            yield Read(rating, self.facts.cite(ws, row, marks[0][0]), label)
        for (c, mark), (col, value) in zip(marks, marks[1:]):
            if c + 1 == col and _c(mark) in ("x", "√", "✓", "✔", "×", "■", "☑") and (rating := _index_rating(value)) is not None:
                self.cite(ws, row, c)
                yield Read(rating, self.facts.cite(ws, row, col), label)

    def cgk_blocks(self, ctx: RuleContext) -> tuple[list[GaugeBlock], list[Read[Decimal] | Unread]]:
        """Only neighbouring indices and ratings in one assessment may be paired."""
        groups: list[GaugeBlock] = []
        requirement: list[Read[Decimal] | Unread] = []
        for ws in ctx.workbook.worksheets if ctx.workbook is not None else ():
            grid = self.grid(ctx, ws)
            # Label start -> observation and bottom right of its value. A PDF subscript can occupy a separate row.
            indices: dict[tuple[int, int], tuple[GaugeIndex, int, int]] = {}
            rows = sorted({row for row, _ in grid})
            below = dict(zip(rows, rows[1:]))
            above = dict(zip(rows[1:], rows))
            plans = self.list_headers(ws, grid) if any(_c(value) == "cgk" for value in grid.values()) else ()
            methods = {
                (r, cols["计划分析类型"])
                for header, cols in plans
                if {"计划分析类型", "特性名称"} <= cols.keys()
                for r in self._list_rows(grid, header, cols, rows[-1])
                if (r, cols["特性名称"]) in grid or (r, cols["量具名称"]) in grid
            }
            headings = set()
            for (row, column), text in sorted(grid.items()):
                word = _c(text)
                label = re.split(r"[:=]", word, maxsplit=1)[0]
                if (row, column) in headings:
                    continue
                start = row
                if label in {"g", "gk"} and "=" in word and _c(grid.get((row - 1, column))) == "c" and self.facts.page_of(ws, row - 1, column) == self.facts.page_of(ws, row, column):
                    start = row - 1
                    label = "c" + label
                if word in {"cg", "cgk"} and {word, _c(grid.get((row, column + 1)))} == {"cg", "cgk"}:
                    # Two adjacent column headings bind the operands of each data row.
                    headings.add((row, column + 1))
                    cg, cgk = (column, column + 1) if word == "cg" else (column + 1, column)
                    left, right = self.facts.cite(ws, row, cg), self.facts.cite(ws, row, cgk)
                    before = len(groups)
                    declared = column + 2
                    rating_label = None
                    if _c(grid.get((row, declared))) in {"判定", "是否合适"}:
                        headings.add((row, declared))
                        rating_label = self.facts.cite(ws, row, declared)
                    owner = column - 1 if _c(grid.get((row, column - 1))) in {"评定", "项目", "组别", "量具名称", "量具编号", "测量设备"} else None
                    for r, written in _body_rows(grid, row, rows[-1]):
                        if _c(grid[r, written[0]]).startswith(("判定", "要求", "是否合适")) or any(_c(grid.get((r, c))) in {"cg", "cgk"} for c in (cg, cgk)):
                            break
                        # A named assessment, placeholder or Excel error can establish a row without a number.
                        key = owner if owner in written else None
                        if key is None and not any(
                            decimal_value(grid[r, c]) is not None or _c(grid[r, c]) in _PLACEHOLDERS or grid[r, c] == UNREADABLE or ws.cell(r, c).data_type == "e" for c in (cg, cgk) if c in written
                        ):
                            break
                        pair = self._index_value(ws, r, cg, "Cg", (left,), key), self._index_value(ws, r, cgk, "Cgk", (right,), key)
                        rating = _index_rating(grid.get((r, declared)))
                        bound = (Read(rating, self.facts.cite(ws, r, declared), rating_label),) if rating_label and rating is not None else ()
                        groups.append(GaugeBlock(f"“{ws.title}”{ref(r, column)}", pair, bound))
                    if len(groups) == before:
                        reason = "未定位到指数表头下的实测值行"
                        groups.append(GaugeBlock(f"“{ws.title}”{ref(row, column)}", (GaugeIndex("Cg", (left,), Unread(reason, left)), GaugeIndex("Cgk", (right,), Unread(reason, right)))))
                elif label in {"cg", "cgk"}:
                    if (row, column) in methods and word == "cgk":
                        continue
                    index, col = self._gauge_index(ctx, ws, grid, start, row, column, "Cg" if label == "cg" else "Cgk")
                    merged = ctx.ops.get_detailed_merge_info(ws, row, col)
                    indices[start, column] = index, row, merged.max_col if merged else col
                elif "要求" in word and ("cg" in word or _c(grid.get((row, column + 1))).startswith("cg")):
                    role = column if "cg" in word else column + 1
                    if role != column:
                        headings.add((row, role))
                        self.cite(ws, row, column)
                    printed = self.facts.cite(ws, row, role)
                    limit_label = _c(grid[row, role])
                    limits = dict.fromkeys(Decimal(match[1]) for match in _INDEX_LIMIT.finditer(limit_label))
                    if limits:
                        requirement.extend(Read(value, printed) for value in limits)
                        continue
                    merged = ctx.ops.get_detailed_merge_info(ws, row, role)
                    adjacent = (merged.max_col if merged else role) + 1
                    match = _INDEX_LIMIT.search(limit_label + _c(grid.get((row, adjacent))))
                    if match and match.start() < len(limit_label):
                        requirement.append(Read(Decimal(match[1]), self.facts.cite(ws, row, adjacent), printed))
                    else:
                        requirement.append(Unread("未能确认要求行所指的 Cg/Cgk 阈值", printed))
            used = set()
            for site, (first, value_row, end) in indices.items():
                if site in used:
                    continue
                row, column = site
                # Vertical pairs can span empty rows. On one row the second label must
                # immediately follow the first value, without a gap between studies.
                block: tuple[GaugeIndex, ...] = (first,)
                last = site
                prior = above.get(row, 0)
                separate_headings = (prior, column) in grid and (prior, end + 1) in grid and (prior, column) not in indices
                for other in ((below.get(value_row, 0), column), (row, end + 1)):
                    if other[0] == row and separate_headings:
                        continue
                    if other in used or other not in indices or (second := indices[other][0]).field == first.field:
                        continue
                    if self.facts.page_of(ws, *site) != self.facts.page_of(ws, *other):
                        continue
                    if other[0] != row:
                        # Two named studies can be stacked with no blank row or repeated heading.
                        first_name = _c(grid.get((row, column - 1)) or grid.get((value_row, column - 1)))
                        second_name = _c(grid.get((other[0], column - 1)) or grid.get((indices[other][1], column - 1)))
                        if first_name and second_name and first_name != second_name:
                            continue
                    block = (first, second)
                    last = other
                    used.add(other)
                    break
                _, r, c = indices[last]
                following = tuple(self._index_ratings(ws, grid, r, column, c)) if len(block) == 2 else ()
                groups.append(GaugeBlock(f"“{ws.title}”{ref(row, column)}", block, following))
        return groups, requirement

    def list_rows(self, ctx: RuleContext, item: Any) -> list[ListedFeature] | None:
        """All spreadsheet list sections, using each section's own equipment and part headings."""
        if str(item.file_url).lower().endswith(".pdf"):
            return None
        aliases = {
            "name": ("特殊特性名称", "sppcname", "特性名称", "特性描述"),
            "value": ("特性值", "规格", "公差"),
            "part": (*_PART_NUMBER_HEADING, "/code"),
            "gauge": ("测量设备", "measuringequipment", "检测设备", "测量工具", "量具"),
        }
        found: list[ListedFeature] = []
        located = False
        with self.open_item(item, resources):
            for ws in ctx.workbook.worksheets if ctx.workbook is not None else ():
                grid = self.grid(ctx, ws)
                headings = header_rows(grid, aliases, require=("name",), exclude={"gauge": ("能力", "capability")}, normalize=_c)
                sections = [(row, cols) for row, cols in headings if len(cols) > 1]
                for i, (row, cols) in enumerate(sections):
                    located = True
                    end = sections[i + 1][0] - 1 if i + 1 < len(sections) else max(grid)[0]
                    bottom = max((m.max_row for m in ws.merged_cells.ranges if m.min_row == row and m.min_col in cols.values()), default=row)
                    # Only a heading explicitly combining product name and code allows a single ID within a name.
                    label = ws.cell(row, cols["part"]).value if "part" in cols else ""
                    combined = number_label(label, combined=True) and not number_label(label)
                    for r, _ in _body_rows(grid, bottom, end):
                        name = grid.get((r, cols["name"]), "")
                        value = grid.get((r, cols["value"]), "") if "value" in cols else ""
                        part = grid.get((r, cols["part"]), "") if "part" in cols else ""
                        gauge = grid.get((r, cols["gauge"]), "") if "gauge" in cols else None
                        if not (name or value) or not (value or gauge or part):
                            continue
                        if combined and not labelled_number(part) and len(ids := parts_in(part)) == 1:
                            part = next(iter(ids))
                        where = f"清单“{ws.title}”第{r}行"
                        places = tuple(Place.of(where, ws, r, c) for c in cols.values())
                        self.feature_places.setdefault((where, name, value, gauge or ""), []).append(places)
                        found.append(ListedFeature(where, part, name, value, gauge))
        return found if located else None

    def drawn_list(self, item: Any) -> tuple[list[ListedFeature], list[EvidenceSource], set[str]]:
        """A PDF special characteristic list without a measuring equipment column: (rows as `list_rows` gives them,
        each with an empty part and equipment; which special characteristic marks have no characteristic picture
        beside them and so are not among the rows; the part numbers its header states).

        A characteristic drawn as a picture is transcribed by the image model (the PFMEA reader's reading of the same
        list); the code compares what it read. A picture that cannot be read keeps an empty specification."""
        from audit.checker_lib.uaes.fmea import Rows
        from audit.checker_lib.uaes.special_characteristics import written_parts

        drawn, unpictured = Rows(self.doc, self.batch, self.facts).drawn_list_rows(item)
        identity = [(number, Place.at(number, self.facts.reads.record(location, raw, version_of(item)))) for number, location, raw in written_parts(str(item.file_url))]
        parts = {number for number, _place in identity}
        rows = []
        for feature in drawn:
            name, value = feature.name or "", feature.dimension or ""
            self.feature_places[(feature.where, name, value, "")] = [(*(place for _, place in identity), *(Place.at(feature.where, site) for site in feature.sources))]
            rows.append(ListedFeature(feature.where, "", name, value, None))
        return rows, unpictured, parts

    def plan_methods(self, ctx: RuleContext, item: Any) -> tuple[list[PlanMethod], str | None]:
        """(every characteristic row of a same-round control plan with what its "评价/测量技术" column writes, the one
        part number its header states or None when that is not legible)."""
        from audit.checker_lib.uaes.control_plan import _independent_name

        out: list[PlanMethod] = []
        name = original_name(item)
        with self.open_item(item, control_plan):
            reader = PlanFacts(self.doc, self.batch, self.facts)
            try:
                part: str | None = reader.part_number(ctx)
            except ReadAbort:
                part = None
            for row in reader.plan(ctx):
                technique = row.cells.get("评价测量技术", "")
                spec = row.cells.get("CP规格公差", "")
                feature = row.cells.get("CP产品特性", "") or row.cells.get("CP过程特性", "")
                cells = [(row.sheet.ws, row.row, row.columns[key]) for key in ("CP规格公差", "评价测量技术", "CP产品特性", "CP过程特性") if key in row.columns and row.cells.get(key)]
                page = None
                if str(item.file_url).lower().endswith(".pdf"):
                    # A machine-transcribed page has no cell positions; its cells are cited by page.
                    mapped = [self.facts.page_of(ws, r, c) for ws, r, c in cells]
                    if any(place is None for place in mapped):
                        cells = [cell for cell, place in zip(cells, mapped) if place is not None]
                    page = next((place for place in mapped if place is not None), None)
                # The row as a supplier finds it: the page and the specification (or name) it writes.
                line = (spec or feature).splitlines()[0].strip() if (spec or feature) else ""
                place = f"第{page}页" if page else row.where
                out.append(PlanMethod(name, place, line, feature, _independent_name(feature, spec), spec_tokens(spec), technique, tuple(cells)))
        return out, part

    def plans(self, ctx: RuleContext, item: Any, *, unread: list[str] | None = None) -> tuple[list[PlanRow], list[PlanTable]]:
        """(rows, tables) of every MSA plan table in `item`: a list whose heading row names a gauge and a characteristic.

        Two gauge lists of one file whose rows agree one by one on 序号 and 量具编号 are
        one plan table (a gauge list with the characteristics, an MSA plan with the analysis types): a core field one
        has no column for is taken from the other's same row, and each plan row is read once. A row that does not
        agree keeps the two apart; each is read as before and its table says why."""
        rows: list[PlanRow] = []
        tables: list[PlanTable] = []
        # An MSA original can be a native-PDF study or note without any optional plan table.
        with self.workbook_of(ctx, item, allow_empty_pdf=True):
            uncertain: dict[tuple[Any, int], int] = {}
            lists = self._gauge_lists(ctx, item, uncertain)
            taken: set[int] = set()
            for plan in lists:
                if "特性名称" not in plan[0].columns or id(plan) in taken:
                    continue
                taken.add(id(plan))
                matches: list[_Joined] = []
                pending: list[_PendingJoin] = []
                apart: list[str] = []
                for other in lists:
                    if id(other) in taken or not {"序号", "量具编号"} <= other[0].columns.keys():
                        continue
                    match = self._align(plan, other)
                    if isinstance(match, _Joined):
                        matches.append(match)
                    elif isinstance(match, UnreadGap):
                        pending.append(_PendingJoin(match, self._possible_fields(item, other)))
                    elif match.reason:
                        apart.append(f"{self._list_where(plan)}与{self._list_where(other)}两张量具表未合起来读：{match.reason}")
                if len(matches) > 1 or (matches and pending):
                    sites = tuple(self.facts.cite(s.ws, s.header, s.columns["量具编号"]) for m in matches for s in m.partner)
                    gap = UnreadGap(point_id=f"{self._list_where(plan)}/multiple", scope_label="计划表配对", reason="有量具表逐行匹配，但仍有其他候选表，无法唯一确定补充字段的来源。", sources=sites)
                    pending.append(_PendingJoin(gap, frozenset(role for m in matches for role in self._possible_fields(item, m.partner))))
                joined = matches[0] if len(matches) == 1 and not pending else None
                if joined:
                    taken.add(id(joined.partner))
                found_rows, table = self._read_list(item, plan, joined, tuple(pending), apart)
                rows.extend(found_rows)
                tables.append(table)
            if unread is not None and uncertain:
                # Continued pages and a proven companion are already covered by their plan.
                for listed in lists:
                    if id(listed) in taken:
                        for segment in listed:
                            uncertain.pop((segment.ws, segment.header), None)
                for (ws, row), col in uncertain.items():
                    self.facts.cite(ws, row, col)
                    page = self.facts.page_of(ws, row, col)
                    unread.append(f"第{page}页" if page else f"“{ws.title}”第{row}行")
        return rows, tables

    def _possible_fields(self, item: Any, segments: list[_Segment]) -> frozenset[str]:
        fields = frozenset(segments[0].columns)
        if "零件号" not in fields and (any(self._part_columns(segment).possible_id for segment in segments) or self._header_parts(item, segments)[2]):
            return fields | {"零件号"}
        return fields

    def _gauge_lists(self, ctx: RuleContext, item: Any, uncertain: dict[tuple[Any, int], int]) -> list[list[_Segment]]:
        """The gauge lists of the open workbook of `item`, each a list continued over the PDF pages it runs on."""
        pdf = str(item.file_url).lower().endswith(".pdf")
        lists: list[list[_Segment]] = []
        for ws in ctx.workbook.worksheets if ctx.workbook is not None else ():
            grid = self.grid(ctx, ws)
            found = [(header, columns) for header, columns in self.list_headers(ws, grid, uncertain) if "特性名称" in columns or {"序号", "量具编号"} <= columns.keys()]
            last, top = max((r for r, _c in grid), default=0), 1
            for n, (header, columns) in enumerate(found):
                end = found[n + 1][0] - 1 if n + 1 < len(found) else last
                previous = lists[-1][-1] if lists else None
                # Conversion may group several original pages into a single worksheet.
                joined = None
                if pdf and previous is not None and previous.rows:
                    last_page = self.facts.page_of(previous.ws, previous.rows[-1], previous.columns["量具名称"])
                    if last_page is not None and self.facts.page_of(ws, header, columns["量具名称"]) == last_page + 1:
                        joined = _continues(previous, grid, header, columns)
                segment = _Segment(ws, grid, header, joined or columns, top, self._list_rows(grid, header, joined or columns, end))
                top = (segment.rows[-1] if segment.rows else header) + 1
                if joined is not None:
                    for earlier in lists[-1]:
                        earlier.columns = joined
                    lists[-1].append(segment)
                else:
                    lists.append([segment])
        return lists

    @staticmethod
    def _list_rows(grid: dict, header: int, columns: dict[str, int], end: int) -> list[int]:
        found = []
        for row, written in _body_rows(grid, header, end):
            # A serial number alone is preprinted stock, but even a remark or date
            # on that row is evidence of actual use and keeps the row in scope.
            if any(c != columns.get("序号") for c in written):
                found.append(row)
        return found

    def _list_where(self, table: list[_Segment]) -> str:
        """A list as a supplier finds it: its pages on a PDF, its sheets on a spreadsheet."""
        pages = [page for segment in table for row in (segment.header, *segment.rows) if (page := self.facts.page_of(segment.ws, row, segment.columns["量具名称"])) is not None]
        if pages:
            return f"第{page_span(pages)}页"
        return "、".join(f"“{title}”" for title in dict.fromkeys(segment.ws.title for segment in table))

    def _row_where(self, segment: _Segment, row: int) -> tuple[str, str]:
        """(the row in a basis, the row as a supplier finds it)."""
        serial = segment.value(row, "序号").strip()
        page = self.facts.page_of(segment.ws, row, segment.columns["量具名称"])
        if page is not None and serial:
            return f"第{page}页序号{serial}", f"第{page}页序号{serial}"
        return f"“{segment.ws.title}”第{row}行", f"第{row}行"

    def _align(self, plan: list[_Segment], other: list[_Segment]) -> _Joined | _Separate | UnreadGap:
        """A serial identifies the row, and its gauge number must agree. An unread key proves neither outcome."""
        if not {"序号", "量具编号"} <= plan[0].columns.keys():
            return _Separate("")
        unread: list[EvidenceSource] = []

        def value(segment: _Segment, row: int, role: str) -> str | None:
            text = segment.value(row, role)
            column = segment.columns[role]
            if UNREADABLE in text or (not text.strip() and self.uncomputed(Sheet(self.scope, segment.ws), row, column)):
                unread.append(self.facts.cite(segment.ws, row, column))
                return None
            return text.strip()

        def keyed(table: list[_Segment]) -> dict[str, list[_GaugeRow]]:
            out: dict[str, list[_GaugeRow]] = {}
            for segment in table:
                for row in segment.rows:
                    serial = value(segment, row, "序号")
                    if serial is not None:
                        out.setdefault(_c(serial), []).append((segment, row))
            return out

        mine, theirs = keyed(plan), keyed(other)
        if "" in mine or "" in theirs:
            return _Separate("有序号为空的行")
        for table in (mine, theirs):
            for serial, rows in table.items():
                if len(rows) > 1:
                    return _Separate(f"序号{serial}在同一张表里出现不止一次")
        if not unread and (alone := sorted(mine.keys() ^ theirs.keys(), key=_serial_order)):
            return _Separate(f"序号{'、'.join(alone[:3])}{'等' if len(alone) > 3 else ''}只在一张表里有")
        pairs: list[tuple[_GaugeRow, _GaugeRow]] = []
        for serial in sorted(mine.keys() & theirs.keys(), key=_serial_order):
            a, b = mine[serial][0], theirs[serial][0]
            x, y = value(*a, "量具编号"), value(*b, "量具编号")
            if x == "" or y == "":
                return _Separate(f"序号{serial}的量具编号有空白")
            if x is None or y is None:
                continue
            if _number_key(x) != _number_key(y):
                return _Separate(f"序号{serial}的量具编号两表不同（“{x or '空'}”与“{y or '空'}”）")
            pairs.append((a, b))
        if unread:
            where = f"{self._list_where(plan)}与{self._list_where(other)}"
            return UnreadGap(point_id=f"{where}/join", scope_label="计划表配对", reason=f"{where}有序号或量具编号未读清，尚不能确认两表能否逐行合并。", sources=tuple(unread))
        return _Joined(other, pairs) if pairs else _Separate("")

    def _header_parts(self, item: Any, segments: list[_Segment]) -> tuple[list[tuple[str, EvidenceSource]], list[Place], bool]:
        """(the part numbers a plan's header writes above the table, where, whether a label was found): after a part-number label in a cell (or
        the cell right of it) above the heading on its sheet, and on a PDF in the text above the table on its page.

        Use both source readings for a scan. A typeset copy may wrap or split the values."""
        sites: list[tuple[str, EvidenceSource]] = []
        places: list[Place] = []
        labelled = False

        def numbers(value: str) -> list[str]:
            return [atom for atom in sorted(parts_in(value)) if pair_identity(atom)]

        for segment in segments:
            for (row, column), text in sorted(segment.grid.items()):
                if not segment.top <= row < segment.header or (value := header_part_value(text)) is None:
                    continue
                labelled = True
                if not value:
                    column = next((c for c in range(column + 1, column + 9) if segment.grid.get((row, c))), 0)
                    value = segment.grid.get((row, column), "")
                if column and (parts := numbers(value)):
                    cell = self.facts.cite(segment.ws, row, column)
                    sites.extend((part, cell) for part in parts)
                    places.append(Place.of(f"“{segment.ws.title}”第{row}行表头", segment.ws, row, column))
        if not str(item.file_url).lower().endswith(".pdf"):
            return sites, places, labelled
        import fitz

        # Every page the table runs over repeats its header (a converted sheet can hold rows of two pages).
        tops: dict[int, list[float]] = {}
        for segment in segments:
            for row in (segment.header, *segment.rows):
                if (area := self.facts.copy_area(segment.ws, row, segment.columns["量具名称"])) is not None:
                    tops.setdefault(area[0], area[1])
        version = version_of(item)
        with fitz.open(self.facts.readable_path(item)) as document:
            for page_number, heading in tops.items():
                if scanned := self.facts.transcribed_page(version, page_number):
                    tokens = scanned.pair.header_tokens(_HEADER_PART_ROLE)
                    if tokens is not None:
                        labelled = True
                        value = " ".join(tokens)
                        if parts := numbers(value):
                            source = evidence_source(version, {"kind": "pdf_page", "page": page_number}, f"{TRANSCRIBED}{value}", visual=True)
                            sites.extend((part, source) for part in parts)
                            places.append(Place.at(f"第{page_number}页表头", source))
                    continue
                page = document[page_number - 1]
                matrix = page.rotation_matrix
                top = (fitz.Rect(heading) * matrix).y0
                lines = []
                obscured: list[fitz.Rect] = []
                for block in printed_blocks(page, obscured=obscured):
                    for line in block.get("lines", ()):
                        text = "".join(span["text"] for span in line["spans"]).strip()
                        shown = fitz.Rect(line["bbox"]) * matrix
                        if text and shown.y1 <= top + 1:
                            lines.append((shown, text, list(line["bbox"])))
                for shown, text, bbox in lines:
                    if (value := header_part_value(text)) is None:
                        continue
                    labelled = True
                    if not value:
                        # A label alone: its value is the next text right of it on the same line of the page.
                        beside = [entry for entry in lines if entry[0].x0 >= shown.x1 - 1 and abs((entry[0].y0 + entry[0].y1) - (shown.y0 + shown.y1)) < shown.height]
                        if not beside:
                            continue
                        other, value, bbox = min(beside, key=lambda entry: entry[0].x0)
                        if any((mask * matrix).intersects(shown | other) for mask in obscured):
                            continue
                        text = f"{text}{value}"
                    if not (parts := numbers(value)):
                        continue
                    source = evidence_source(version, {"kind": "pdf_region", "page": page_number, "bbox": bbox, "coordinate_system": "pdf_points_unrotated"}, value)
                    sites.extend((part, source) for part in parts)
                    places.append(Place.at(f"第{page_number}页表头", source))
        return sites, places, labelled

    def _part_columns(self, segment: _Segment) -> _PartColumns:
        # A possible row-specific ID rules out a page-wide default. Both readings must name an ID
        # column before we use its cells. A scope label (e.g. product name) alone is insufficient.
        ids = {compact(label) for label in resources.PART_NUMBER_FIELDS}
        names = {compact(label) for label in resources.PLAN_NAME_COLUMNS_WITH_PART}
        headings = segment.headings
        disputed = self._heading_readings(segment.ws, segment.header, headings)
        labels = {c: {compact(s) for s in disputed.get(c, (text,))} for c, text in headings.items()}
        own = tuple(c for c, values in labels.items() if values <= ids)
        fallback = () if own else tuple(c for c, values in labels.items() if values <= names)
        possible = {label for c, values in labels.items() if c in disputed or c == segment.columns.get("零件号") for label in values}
        possible_id = bool(own or possible & ids) or any(word in label for label in possible for word in _PART_NUMBER_HEADING)
        return _PartColumns(own, fallback, possible_id)

    def _read_list(
        self,
        item: Any,
        plan: list[_Segment],
        joined: _Joined | None,
        pending: tuple[_PendingJoin, ...],
        apart: list[str],
    ) -> tuple[list[PlanRow], PlanTable]:
        """Only proven row pairs can supply a field from a second table."""
        partner = joined.partner if joined else []
        segments = [*plan, *partner]
        sources: list[tuple[_GaugeRow, ...]] = [*joined.rows] if joined else [((segment, row),) for segment in plan for row in segment.rows]
        roles = list(dict.fromkeys(role for segment in segments for role in segment.columns))
        part_columns = {id(segment): self._part_columns(segment) for segment in segments}
        in_table = any(columns.possible_id for columns in part_columns.values())
        header_sites, header_places, header_labelled = ([], [], False) if in_table else self._header_parts(item, segments)
        header_parts = list(dict.fromkeys(value for value, _ in header_sites))
        # A list continued over pages repeats its heading: a heading cell one page's transcription could not read is
        # spelled by the same column on another page of that list.
        spelled: dict[int, dict[int, str]] = {}
        for listed in (plan, partner):
            known: dict[int, str] = {}
            for segment in listed:
                for c, text in segment.headings.items():
                    if UNREADABLE not in text:
                        known.setdefault(c, text)
            spelled.update({id(segment): known for segment in listed})
        extra = {}
        for segment in segments:
            for c, text in segment.headings.items():
                text = text if UNREADABLE not in text else spelled[id(segment)].get(c, text)
                if c not in segment.columns.values() and "备注" not in _c(text):
                    extra[(id(segment), c)] = text
        found: list[PlanRow] = []
        for cells in sources:
            values: dict[str, str] = {}
            fields: dict[str, Place] = {}
            for role in roles:
                options = [(segment, row) for segment, row in cells if role in segment.columns]
                # Evidence points to the cell that actually writes the field.
                segment, row = next(((s, r) for s, r in options if s.value(r, role).strip() and UNREADABLE not in s.value(r, role)), options[0])
                values[role] = segment.value(row, role)
                fields[role] = Place.of(role, segment.ws, row, segment.columns[role])
            empty = [_text(text) for (key, c), text in extra.items() for segment, row in cells if id(segment) == key and not segment.grid.get((row, c))]
            values["_extra"] = "；".join(dict.fromkeys(empty))
            segment, row = cells[0]
            basis, where = self._row_where(segment, row)
            place = Place.of(basis, segment.ws, row, segment.columns.get("量具名称") or segment.columns.get("序号") or 1)
            sites = header_sites.copy()
            part_open = any("零件号" in join.possible for join in pending)
            for segment_, row_ in cells:
                columns = part_columns[id(segment_)]
                part_open |= columns.possible_id and not columns.ids
                for c in (*columns.ids, *columns.names):
                    raw = segment_.grid.get((row_, c), "").strip()
                    part_open |= UNREADABLE in raw
                    atoms = [raw] if c in columns.ids else sorted(parts_in(raw))
                    if not atoms:
                        continue
                    self.cite(segment_.ws, segment_.header, c)
                    observed = self.facts.cite(segment_.ws, row_, c)
                    sites.extend((value, observed) for value in atoms if _c(value) and _c(value) not in _PLACEHOLDERS | _DECLARED_NA and UNREADABLE not in value)
                    part_place = fields.get("零件号")
                    if part_place is not None and part_place.cell == (segment_.ws, row_, c):
                        part_place.source = observed
            if header_parts and not values.get("零件号", "").strip():
                values["零件号"], fields["零件号"] = "、".join(header_parts), header_places[0]
            found.append(PlanRow(item, segment.ws.title, row, values, place, fields, tuple(sites), where, part_open))
        notes = list(apart)
        if partner:
            notes.insert(0, f"{self._list_where(plan)}与{self._list_where(partner)}两张量具表的序号和量具编号逐行一致，合起来按一张计划表读")
        if header_parts:
            notes.append(f"零件号/适用范围取表头所写{'、'.join(header_parts)}" + ("，表头写了不止一个零件号，计划的零件号定不下来" if len(header_parts) > 1 else ""))
        where = self._list_where(plan) + (f"与{self._list_where(partner)}" if partner else "")
        # A claim about a missing column needs every inspected heading, including the aligned list.
        headings = {(id(segment), col): self.facts.cite(segment.ws, segment.header, col) for segment in segments for col in segment.headings}
        gauge_headings = tuple(headings[id(segment), segment.columns[role]] for segment in plan for role in ("量具名称", "特性名称") if role in segment.columns)
        unread = tuple(headings[id(segment), col] for segment in segments for col, text in segment.headings.items() if UNREADABLE in text and col not in spelled[id(segment)])
        gaps = (UnreadGap(point_id=f"{where}/header", scope_label="计划表列头", reason="有列头未读清，尚不能确认计划表缺少哪一列。", sources=unread),) if unread else ()
        heading = ReadScope(total=len(headings), checked=len(headings) - len(unread), unread=gaps, searched_sources=tuple(headings.values()))
        if header_parts and "零件号" not in roles:
            roles.append("零件号")
        return found, PlanTable(item, where, frozenset(roles), heading, pending, gauge_headings, header_labelled, tuple(notes), tuple(header_places))

    def absent_plan_identity(self, rows: list[PlanRow], tables: list[PlanTable]) -> tuple[EvidenceSource, ...]:
        """Repair locations only if every active row actually lacks the required part/scope field.

        A valid project name can satisfy MSA:1 without determining a part for MSA:6. A missing
        formula result or an unlocated PDF cell is not an observed blank either.
        """
        if not rows or not tables or any(row.part_number or row.part_candidates or _c(row.values.get("零件号")) for row in rows):
            return ()
        item = tables[0].item
        if self.facts.coverage_gap(item):
            return ()
        # Reuse the reader's exact citations. Diagnostics must not manufacture a new check or
        # turn a legacy NG/UNABLE into a conversion error merely to produce a more precise message.
        sources: list[EvidenceSource] = []
        for table in tables:
            if "零件号" not in table.roles:
                if table.pending or table.header_labelled or not table.heading.is_complete:
                    return ()
                sources.extend(table.heading.searched_sources)
        try:
            if self.unread_pages(item):
                return ()
            for row in rows:
                if "零件号" not in row.values:
                    continue
                place = row.fields.get("零件号")
                if place is None or place.source is None or place.cell is None:
                    return ()
                ws, r, c = place.cell
                if self.uncomputed(Sheet(self.scope, ws), r, c):
                    return ()
                sources.append(place.source)
        except (OSError, ValueError, KeyError, ReadAbort, ExcelLoadError, FileDataError):
            return ()  # Original/uncached formula unavailable for attributing blame; keep the existing verdict.
        if any(source.kind != "structure" or source not in self.facts.reads.sources for source in sources):
            return ()
        return tuple(sources)

    def sheet_report(self, ctx: RuleContext, item: Any, ws: Any) -> Report | None:
        grid = self.grid(ctx, ws)
        if not grid:
            return None
        words = [_c(text) for text in grid.values()]
        has = lambda *terms: any(term in word for word in words for term in terms)  # noqa: E731
        if any(word.startswith("cgk=") or word == "cgk" for word in words):
            kind = "Cgk"
        elif ("kappa" in _c(ws.title) or "kappa" in words) and (
            not any("特性名称" in roles for _, roles in self.list_headers(ws, grid)) or any(compact(_text(value).partition(":")[0]) in _RESULT for value in grid.values())
        ):
            kind = "Kappa"
        elif has("计数型") and any(_CONCLUSION_LABEL.match(word) for word in words):
            kind = "Attr"
        elif has(*_GRR_TERMS) and any(_CONCLUSION_LABEL.match(word) for word in words):
            kind = "GRR"
        else:
            return None
        report = Report(kind, item, f"“{ws.title}”", title=ws.title, mentions_grr=has(*_GRR_TERMS))
        if kind == "Kappa":
            subjects = self.label_cells(grid, ("分析对象", "研究对象"))
            first = min(grid)
            if "kappa" in _c(grid[first]):
                subjects.append((*first, grid[first]))
            report.observations["subject"] = [(value, (ws, r, c)) for r, c, value in subjects]
        area_cells = self.area_label_cells(grid)
        gauge_cells = [(r, c, value) for r, c, value in self.label_cells(grid, (*resources.GAUGE_NAME, "测量工具名称")) if _c(value) not in _PLACEHOLDERS]
        gauge_cells += [(r, c, value) for (r, c, value), field in area_cells if field == "gauge" and _c(value) not in _PLACEHOLDERS]
        report.names = [value for _r, _c2, value in gauge_cells]
        report.observations["gauge"] = [(value, (ws, r, c)) for r, c, value in gauge_cells]
        if kind == "Cgk":
            # The gauge number of a Cg/Cgk record is its equipment area's 编号 field, or a gauge-number label elsewhere;
            # a bilingual label ("编号: Equipment No.:") is no number.
            equipment = [cell for cell, field in self.area_label_cells(grid, blank=True) if field == "number"]
            number_cells = [cell for cell in (*equipment, *self.label_cells(grid, resources.GAUGE_NUMBER)) if _c(cell[2]) and _c(cell[2]) not in _PLACEHOLDERS]
            report.unnumbered = bool(equipment) and not number_cells
            if report.unnumbered:
                # A plan number written elsewhere must be a whole identifier in a single cell.
                report.observations["identifier"] = [(token, (ws, r, c)) for (r, c), raw in grid.items() for token in sorted(parts_in(raw) | {_number_key(raw)})]
        else:
            number_cells = [(r, c, value) for r, c, value in self.label_cells(grid, (*resources.GAUGE_NUMBER, "编号")) if _c(value) not in _PLACEHOLDERS]
        report.numbers = [value for _r, _c2, value in number_cells]
        report.observations["number"] = [(value, (ws, r, c)) for r, c, value in number_cells]
        # A dimension unit belongs to a declared measurement field or to an
        # explicit measurement-unit field, never to the gauge range or the plan.
        dimension_labels = {compact(label): field for field, aliases in resources.MEASUREMENT_FIELDS.items() for label in aliases}
        data: dict[str, list[tuple[int, int, str]]] = {"parameter": [], "limit": [], "unit": []}
        unit_places: dict[str, list[tuple[int, int, str]]] = {"parameter": [], "limit": []}
        for (row, col), text in grid.items():
            heading, _, inline = _text(text).partition(":")
            label, unit = split_unit_header(heading)
            field = dimension_labels.get(compact(label))
            if not field:
                continue
            if unit and field != "unit":
                unit_places[field].append((row, col, unit))
            if inline.strip():
                data[field].append((row, col, inline.strip()))
            else:
                merged = ctx.ops.get_detailed_merge_info(ws, row, col)
                next_col = (merged.max_col if merged else col) + 1
                if value := grid.get((row, next_col)):
                    data[field].append((row, next_col, value))
        parameter_cells, limit_cells = data["parameter"], data["limit"]
        # A standalone unit field can describe the same row or an adjoining
        # registration row, not a separate section after intervening fields.
        value_rows = {r for r, _, _ in parameter_cells + limit_cells}
        scope = set(value_rows)
        rows = sorted({r for r, _ in grid})
        for before, after in zip(rows, rows[1:]):
            if before in value_rows:
                scope.add(after)
            if after in value_rows:
                scope.add(before)
        common = [cell for cell in data["unit"] if cell[0] in scope]

        def located(cells):
            return tuple(TextAt(text, self.facts.cite(ws, r, c)) for r, c, text in cells)

        report.parameter_sources, report.limit_sources = located(parameter_cells), located(limit_cells)
        characteristic = [value for _, _, value in parameter_cells]
        report.parameter_units, report.limit_units = located([*unit_places["parameter"], *common]), located([*unit_places["limit"], *common])
        report.study_cells = tuple(dict.fromkeys((ws, r, c) for r, c, _ in (*parameter_cells, *limit_cells, *unit_places["parameter"], *unit_places["limit"], *common)))
        outcome_scales = {"go/no-go", "go/nogo", "gonogo", "ok/ng", "okng", "pass/fail", "passfail"}
        report.studied = tuple(v for v in characteristic if _c(v) not in _PLACEHOLDERS and _c(v) not in outcome_scales)
        report.observations["feature"] = [(v, (ws, r, c)) for r, c, v in parameter_cells if v in report.studied]
        limits = [value for _, _, value in limit_cells]
        report.limits = tuple(v for v in limits if _c(v) not in _PLACEHOLDERS and _c(v) not in outcome_scales)
        characteristic += limits
        id_labels = {compact(label) for label in resources.PART_NUMBER_FIELDS}
        name_labels = {compact(label) for label in resources.PART_NAME_AS_NUMBER_FIELDS}

        def labelled(label: str, labels: set[str]) -> bool:
            # A bilingual form prints both names in one cell ("零件号 Part Number", "Part Number零件号"); each half is a known label.
            key = compact(label)
            if key in labels:
                return True
            zh = "".join(ch for ch in key if not ch.isascii())
            latin = "".join(ch for ch in key if ch.isascii())
            return bool(zh and latin) and zh in labels and latin in labels

        subject_cells: list[tuple[int, int, str]] = []
        name_cells: list[tuple[int, int, str]] = []
        bare_name_cells: list[tuple[int, int, str]] = []
        part_field = False
        for (r, c, v), field in area_cells:
            if field == "part" and kind == "Cgk":
                part_field = True
                if _c(v) not in _PLACEHOLDERS | _DECLARED_NA:
                    subject_cells.append((r, c, v.strip()))
            elif field == "name" and _c(v) not in _PLACEHOLDERS | _DECLARED_NA:
                name_cells.extend((r, c, atom) for atom in sorted(parts_in(v)))
        area_labels = {self.area_key(label) for labels in (resources.EQUIPMENT_GAUGE_NAME, resources.CGK_CHARACTERISTIC_PART_NUMBER, resources.CHARACTERISTIC_PART_NAME) for label in labels}
        for (r, c), text in grid.items():
            if self.area_key(text) in area_labels:
                continue
            label, _, inline = unicodedata.normalize("NFKC", _text(text)).partition(":")
            if labelled(label, id_labels):
                found, part_field = subject_cells, True
            elif labelled(label, name_labels):
                found = name_cells
            elif compact(label) == "name":
                found = bare_name_cells
            else:
                continue
            merged = ctx.ops.get_detailed_merge_info(ws, r, c)
            vr, vc = r, c if inline.strip() else (merged.max_col if merged else c) + 1
            v = inline.strip() or grid.get((r, vc), "")
            # A stacked form prints the value under its label ("零件号 Part Number" over "F01RD0YA40"); the cell to the
            # right is then the next label ("制表人"). Only a written identifier there is read, never a label.
            below = grid.get(((merged.max_row if merged else r) + 1, c), "")
            if not inline.strip() and not re.search(r"\d", v) and re.search(r"\d", below):
                vr, vc, v = (merged.max_row if merged else r) + 1, c, below
            if v and _c(v) not in _PLACEHOLDERS | _DECLARED_NA:
                # A part-name field contributes only the part number written in it, never the name. A field labelled
                # just "Name" counts only when it writes exactly one whole ID atom.
                atoms = [v.strip()] if found is subject_cells else sorted(parts_in(v))
                if found is not bare_name_cells or len(atoms) == 1:
                    found.extend((vr, vc, atom) for atom in atoms)
        # 零件名称 stands in for 零件号 only on a report without a part-number field of its own. Without either, a
        # "Name" field ("Name | F01R20V040") states the part number (product owner, 2026-12-04); "Part name" and
        # "Measure name" are not that field.
        subject_cells = subject_cells or name_cells or ([] if part_field else bare_name_cells)
        report.subject_codes = frozenset(v for _r, _c2, v in subject_cells)
        report.observations["part"] = [(value, (ws, r, c)) for r, c, value in subject_cells]
        report.identity_cells = tuple(dict.fromkeys((ws, r, c) for r, c, _value in (*subject_cells, *gauge_cells)))
        report.characteristic = " ".join(value for value in characteristic if _c(value) not in _PLACEHOLDERS)
        report.place = Place.of(report.where, ws, 1, 1) if self.mine(item) else None

        def original(row: int, column: int) -> str:
            raw = ws.cell(row, column).value
            return raw if isinstance(raw, str) and not raw.startswith("=") else grid.get((row, column), "")

        for (row, column), cell in sorted(grid.items()):
            word = _c(cell)
            fields = re.split("[:：]", original(row, column), maxsplit=1)
            label, inline = fields[0], fields[1].strip() if len(fields) > 1 else ""
            if role := _STUDY_FIELDS.get(compact(label)):
                merged = ctx.ops.get_detailed_merge_info(ws, row, column)
                field_col = column if inline else (merged.max_col if merged else column) + 1
                field_value = inline or grid.get((row, field_col), "")
                if field_value and compact(field_value) not in _STUDY_FIELDS:
                    report.observations.setdefault(role, []).append((field_value, (ws, row, field_col)))
            if kind == "GRR":
                if compact(label) in _RESULT:
                    # Read the actual result field, not a rubric or an unselected
                    # checkbox further along the same row.
                    merged = ctx.ops.get_detailed_merge_info(ws, row, column)
                    next_col = (merged.max_col if merged else column) + 1
                    result = inline or original(row, next_col)
                    if result and not result.startswith("□"):
                        report.conclusions.append(result)
                        report.observed("conclusion", result, (ws, row, column if inline else next_col))
                elif word in {"%grr", "%r&r", "ndc"} and (value := grid.get((row, column + 1))):
                    if re.fullmatch(r"-?\d+(?:\.\d+)?%?", _c(value)):
                        number = Decimal(_c(value).rstrip("%"))
                        if word != "ndc" and _stores_percent(ws.cell(row, column + 1)) and not value.endswith("%"):
                            number *= 100
                        report.observed("ndc" if word == "ndc" else "%GRR", number, (ws, row, column + 1))
                elif re.match(r"^%(grr|r&r)=", word):
                    if operand := self.formula_value(grid, row, column, ws=ws):
                        amount, rr, cc = operand
                        report.observations.setdefault("%GRR", []).append((amount, (ws, rr, cc)))
                elif re.match(r"^ndc=", word):
                    if operand := self.formula_value(grid, row, column):
                        amount, rr, cc = operand
                        report.observations.setdefault("ndc", []).append((amount, (ws, rr, cc)))
            elif kind in ("Kappa", "Attr"):
                if compact(label) in _RESULT:
                    values = [(column, inline)] if inline else self.right(grid, row, column, gap=0)
                    for c, value in values:
                        if value.endswith((":", "：")) or compact(value) in _RESULT:
                            break
                        report.conclusions.append(inline or original(row, c))
                        report.observed("conclusion", report.conclusions[-1], (ws, row, c))
                elif word == "kappa" or ("kappa" in word and any(term in word for term in ("总体", "整体", "overall"))):
                    report.observations.setdefault("method", []).append(("Kappa", (ws, row, column)))
                    for c, value in self.right(grid, row, column):
                        if "kappa" in _c(value):
                            break
                        if re.fullmatch(r"-?\d+(?:\.\d+)?", _c(value)):
                            number = Decimal(_c(value))
                            report.observed("Kappa" if word == "kappa" else "overall", number, (ws, row, c))
                            if word == "kappa" and _KAPPA_REFERENCE.fullmatch(_c(grid.get((row - 1, c)))):
                                report.observed("kappa_comparison", grid[row - 1, c], (ws, row - 1, c))
            if kind == "GRR":
                role = _SUPPORT.get(compact(label))
                if role:
                    merged = ctx.ops.get_detailed_merge_info(ws, row, column)
                    c = column if inline.strip() else (merged.max_col if merged else column) + 1
                    value = inline.strip() or original(row, c)
                    report.supports.setdefault(role, []).append(value)
                    report.observed(role, value, (ws, row, c if value else column))
        return report

    @staticmethod
    def formula_value(grid: dict, row: int, column: int, ws: Any = None) -> tuple[Decimal, int, int] | None:
        """The computed value under a formula label: the first number written after an "=" cell in the next rows."""
        for r in range(row + 1, row + 4):
            for c in range(max(1, column - 3), column + 6):
                if _c(grid.get((r, c), "")) == "=" and (value := grid.get((r, c + 1))) is not None and re.fullmatch(r"-?\d+(\.\d+)?%?", _c(value)):
                    number = Decimal(_c(value).rstrip("%"))
                    # A spreadsheet percentage cell stores a fraction (0.0415 = 4.15%).
                    if ws is not None and not _c(value).endswith("%") and _stores_percent(ws.cell(r, c + 1)):
                        number *= 100
                    return number, r, c + 1
        return None

    def pdf_reports(self, item: Any) -> list[Report]:
        import fitz

        found: list[Report] = []
        records: dict[str, Report] = {}
        # Scanned pages the vision model transcribed are read from the readable copy, at their own page numbers.
        path = self.readable_path(item)
        scanned = set(scanned_pages(path))
        with fitz.open(path) as document:
            pages = []
            for page in document:
                if page.number + 1 not in scanned:
                    covered: list[fitz.Rect] = []
                    regions = [(line["bbox"], raw) for block in printed_blocks(page, obscured=covered) for line in block["lines"] if (raw := "".join(span["text"] for span in line["spans"]).strip())]
                    pages.append((page.number + 1, regions, covered))
        for number, regions, obscured in pages:
            lines = [raw for _box, raw in regions]
            if not lines:
                continue
            text = " ".join(lines)
            head = " ".join(lines[:3])

            def after(label: str, offset: int, role: str) -> str:
                index = next((i for i, line in enumerate(lines) if _c(line).rstrip(":") == _c(label)), None)
                # Suppressed lines invalidate offsets in PDF text order.
                if obscured or index is None or index + offset >= len(regions):
                    return ""
                box, value = regions[index + offset]
                cite_value(report, box, label, value)
                report.observations.setdefault(role, []).append((value, report.pdf_evidence[-1]))
                return value

            def row_values(box):
                # Production PDFs can encode the label and its value as separate text runs.
                y = (box[1] + box[3]) / 2
                stop = min((mask.x0 for mask in obscured if mask.y0 <= y <= mask.y1 and mask.x1 > box[2]), default=float("inf"))
                return sorted(
                    ((other, raw) for other, raw in regions if other[0] >= box[2] - 1 and other[2] <= stop and abs((other[1] + other[3]) / 2 - y) <= 0.35 * (box[3] - box[1])),
                    key=lambda entry: entry[0][0],
                )

            def cite_value(report, box, label, raw):
                version = version_of(item)
                if self.facts.transcribed_page(version, number):
                    # A transcribed page has no positions of the original; the excerpt says it was machine-transcribed.
                    report.pdf_evidence.append(evidence_source(version, {"kind": "pdf_page", "page": number}, f"{TRANSCRIBED}{raw}", visual=True))
                    return
                locator = {"kind": "pdf_region", "page": number, "bbox": box, "coordinate_system": "pdf_points_unrotated"}
                report.pdf_evidence.append(evidence_source(version, locator, raw))

            if any("重复性及再现性分析报告" in _c(line) or "gr&r报告" == _c(line) for line in lines):
                report = Report("GRR", item, f"第{number}页", title=head)
                for box, raw in regions:
                    label, _sep, inline = re.split(r"([:：=])", raw, maxsplit=1) if re.search(r"[:：=]", raw) else (raw, "", "")
                    role = compact(label)
                    if role not in _RESULT | _SUPPORT.keys() | _STUDY_FIELDS.keys() | {"零件代号", "零件号", "量具名称", "量具编号", "特性", "测量参数", "%r&r", "%grr", "ndc"}:
                        continue
                    adjacent = row_values(box)
                    value = inline.strip()
                    where = box
                    if not value and adjacent:
                        where, value = adjacent[0]
                    if role in _STUDY_FIELDS:
                        if value and compact(value) not in _STUDY_FIELDS:
                            cite_value(report, where, label, raw if inline.strip() else value)
                            report.observations.setdefault(_STUDY_FIELDS[role], []).append((value, report.pdf_evidence[-1]))
                        continue
                    if role in _RESULT:
                        if value:
                            report.conclusions.append(value)
                    elif role in _SUPPORT:
                        if not value:  # The blank or graphical cell is not proof that an attachment does not exist.
                            continue
                        report.supports.setdefault(_SUPPORT[role], []).append(value)
                    elif role in {"零件号", "零件代号"} and value:
                        report.subject_codes |= {value}
                    elif role == "量具名称" and value:
                        report.names.append(value)
                    elif role == "量具编号" and value:
                        report.numbers.append(value)
                    elif role in {"特性", "测量参数"} and value:
                        report.characteristic = value
                        report.studied += (value,)
                    elif role == "ndc":
                        if not re.fullmatch(r"\d+(?:\.\d+)?", _c(value)):
                            continue
                    elif role in {"%grr", "%r&r"}:
                        if not re.fullmatch(r"\d+(?:\.\d+)?%", _c(value)):
                            continue
                    else:
                        continue
                    if value:
                        cite_value(report, where, label, raw if inline.strip() else value)
                        witness = report.pdf_evidence[-1]
                        if role in _RESULT:
                            pair = "conclusion", value
                        elif role in {"%grr", "%r&r"}:
                            pair = "%GRR", Decimal(_c(value).rstrip("%"))
                        elif role == "ndc":
                            pair = "ndc", Decimal(_c(value))
                        elif role in {"零件号", "零件代号"}:
                            pair = "part", value
                        elif role == "量具名称":
                            pair = "gauge", value
                        elif role in {"特性", "测量参数"}:
                            pair = "feature", value
                        elif role in _SUPPORT:
                            pair = _SUPPORT[role], value
                        else:
                            continue
                        report.observations.setdefault(pair[0], []).append((pair[1], witness))
                found.append(report)
            elif "Attribute Report" in head:
                record = re.search(r"Record No:\s*(\S+)", text)
                key = record.group(1) if record else str(number)
                existing = records.get(key)
                if existing is None:
                    report = Report("Attr", item, f"第{number}页起（Record No {key}）", title=head)
                    for index, (box, raw) in enumerate(regions):
                        label, _, inline = unicodedata.normalize("NFKC", raw).partition(":")
                        if compact(label) not in {"partnumber", "partno.", "partno", "零件号"}:
                            continue
                        # The label of the next column ("Gage Number") is no value: this form writes each value on the
                        # line under its row of labels, where its Gage Name is read too.
                        adjacent = [entry for entry in row_values(box) if compact(entry[1]) not in _ATTRIBUTE_FORM_LABELS]
                        if not adjacent and not obscured and index + 3 < len(regions) and compact(regions[index + 1][1]) in _ATTRIBUTE_FORM_LABELS:
                            adjacent = [regions[index + 3]]
                        if inline.strip() or adjacent:
                            target, value = (box, inline.strip()) if inline.strip() else adjacent[0]
                            report.subject_codes |= {value.strip()}
                            cite_value(report, target, label, value)
                            report.observations.setdefault("part", []).append((value.strip(), report.pdf_evidence[-1]))
                    gauge = after("Gage Name", 3, "gauge")
                    report.names = [gauge] if gauge else []
                    gauge_number = after("Gage Number", 3, "number")
                    report.numbers = [gauge_number] if _c(gauge_number) not in _PLACEHOLDERS else []
                    report.characteristic = after("Denote Requirement", 5, "feature")
                    report.studied = (report.characteristic,) if report.characteristic else ()
                    records[key] = report
                    found.append(report)
                else:
                    report = existing
                report.mentions_grr |= any(term in _c(text) for term in _GRR_TERMS)
                for box, line in regions:
                    word = _c(line)
                    if word in {"kappa", "overallkappa"}:
                        cite_value(report, box, line, line)
                        report.observations.setdefault("method", []).append(("Kappa", report.pdf_evidence[-1]))
                        for where, raw in row_values(box):
                            if "kappa" in _c(raw):
                                break
                            if re.fullmatch(r"-?\d+(?:\.\d+)?", _c(raw)):
                                amount = Decimal(_c(raw))
                                cite_value(report, where, line, raw)
                                report.observations.setdefault("Kappa" if word == "kappa" else "overall", []).append((amount, report.pdf_evidence[-1]))
                    elif match := re.fullmatch(r"conclude(?:[:：]\s*(.+)|(Good|Marginal|Acceptable|Unacceptable|Poor|OK|NG|Pass|Fail))?", line, re.I):
                        # A PDF can concatenate the heading with the first rating. Never consume unlabelled words elsewhere on the page.
                        for where, raw in ([(box, match[1] or match[2])] if match[1] or match[2] else []) + row_values(box):
                            report.conclusions.append(raw)
                            cite_value(report, where, line, raw)
                            report.observations.setdefault("conclusion", []).append((raw, report.pdf_evidence[-1]))
                if report.kappas or report.overall:
                    report.kind = "Kappa"
        return found


MEASUREMENT_LAYOUT = combine(resources.DOCUMENT, pgqp1.DOCUMENT, control_plan.DOCUMENT)
MEASUREMENT_SHEETS = tuple(sheet.canonical_name for sheet in resources.DOCUMENT[0])
read_msa = read_tables(MsaFacts, MEASUREMENT_LAYOUT, resources.PDF_SPECS, MEASUREMENT_SHEETS)
read_msa_or_pages = read_tables(MsaFacts, MEASUREMENT_LAYOUT, resources.PDF_SPECS, MEASUREMENT_SHEETS, pdf="tables_or_pages")


# Geometric tolerances, as written in characteristic names and specifications.
_GEOMETRIC = ("⊥", "◎", "○", "⌒", "∥", "//", "⌭", "位置度", "垂直度", "同轴度", "平行度", "轮廓度", "圆度", "圆柱度", "平面度", "直线度", "跳动", "对称度", "倾斜度")


def _other_feature(name: str, requirement: str, studied: tuple[str, ...]) -> bool:
    """The report's single study is plainly another characteristic: a size where a geometric tolerance is required
    (and none of the tolerance's numbers is the studied value), or a size of another nominal. A leading count
    ("2X", "4X") only says how many places carry the characteristic."""
    if len(studied) != 1 or (study := _dimension(_c(studied[0]))) is None:
        return False
    wanted = re.sub(r"^\d+[x×]", "", _c(requirement))
    if any(term in _c(name) or term in wanted for term in _GEOMETRIC):
        return all(Decimal(number) != study[1] for number in re.findall(r"\d+(?:\.\d+)?", wanted))
    target = _dimension(wanted)
    return target is not None and target[0] == study[0] and target[1] != study[1]


def characteristic_match(name: str, requirement: str, report: Report, *, unique_name: bool, unique_requirement: bool, linear_default: bool = False, linear: bool = False) -> bool | None:
    """Compare an explicitly labelled study parameter, not numbers anywhere on the sheet.
    Different nominal dimensions or different Rz limits exclude coverage. Equal numbers
    alone cannot identify a feature; unresolved specs and duplicate identities stay open."""
    written = {_c(v) for v in report.studied if _c(v) and _c(v) not in _PLACEHOLDERS}
    if not written:
        if (
            report.names
            and not report.limits
            and (report.parameter_sources or report.limit_sources)
            and all(_c(str(src.text)) in _PLACEHOLDERS for src in (*report.parameter_sources, *report.limit_sources))
        ):
            return False
        return None
    if _other_feature(name, requirement, report.studied):
        return False

    if re.match(r"^[φΦ⌀Øø+−.\d-]", _text(requirement)) and len(report.studied) == 1 and re.match(r"^[φΦ⌀Øø+−.\d-]", _text(report.studied[0])):
        result = match_bounds(requirement, report.studied[0], report, linear_default=linear_default, linear=linear)
        return result if unique_requirement or result is False else None
    target = _dimension(_c(requirement))
    readings = [_dimension(w) for w in written]
    if target and all(v and v[0] == target[0] and v[1] != target[1] for v in readings):
        return False
    if unique_name and len(written) == 1 and _c(name) in written and not readings[0] and re.search(r"[a-z\u4e00-\u9fff]", _c(name)):
        return True
    if target and unique_requirement and len(written) == 1 and (study := readings[0]) and study[:2] == target[:2]:
        # Require the whole value (Rz limit or numeric dimension with tolerance), not a shared nominal.
        limits = {_c(v).strip("()") for v in report.limits}
        if target[0]:
            return True if not limits or all(_dimension(v) == target for v in limits) else None
        if target[2] and ((study[2] == target[2] and not limits) or (not study[2] and limits == {target[2]})):
            return True
    return None


def plan_feature_match(feature: str, report: Report) -> bool | None:
    """The report must study the plan characteristic, not just mention a gauge or a number."""
    if not report.studied:
        return False if not report.limits else None
    observed = {_text(v) for v in report.studied}
    if len(observed) != 1:
        return None
    written = next(iter(observed))
    expected = _c(feature)
    if not expected or expected in _DECLARED_NA | _PLACEHOLDERS:
        return None
    # A named characteristic can be matched literally. An isolated number,
    # range or nominal/tolerance must establish the full physical interval.
    # MSA:2: a studied parameter or tolerance without a unit is compared in millimetres when it is a linear dimension;
    # a study made with a gauge that measures only length studies a linear dimension.
    linear = measures_length(report)
    if re.match(r"^[φΦ⌀Øø+−.\d-]", _text(feature)):
        return match_bounds(feature, written, report, linear_default=True, linear=linear)
    if _c(written) == expected:
        return True
    return characteristic_match(feature, feature, report, unique_name=True, unique_requirement=True, linear_default=True, linear=linear)


# Gauges that measure nothing but a length: what they study is a linear dimension, whatever unit the report leaves out.
_LENGTH_GAUGES = frozenset({"卡尺", "千分尺", "高度规"})


def measures_length(report: Report) -> bool:
    families = {gauge_family(name) for name in report.names if _c(name)}
    return bool(families) and families <= _LENGTH_GAUGES


def match_bounds(feature, written, report, *, linear_default=False, linear=False):
    expected = parse_spec(TextAt(feature), diameter=True, linear_default=linear_default).value
    if not expected or expected.bounds() is None:
        return None
    nominal = next((src for src in report.parameter_sources if _text(src.text) == written), TextAt(written, report.where))
    if len(report.limits) == 1:
        limit = next((src for src in report.limit_sources if _text(src.text) == report.limits[0]), TextAt(report.limits[0], report.where))
        data = parse_split_spec(nominal, limit, nominal_units=report.parameter_units, deviation_units=report.limit_units, linear_default=linear_default, linear=linear)
        observed = data.value.bounds() if data.value else None
    elif not report.limits and (spec := parse_spec(nominal, units=report.parameter_units, diameter=True, linear_default=linear_default, linear=linear).value):
        observed = spec.bounds()
    else:
        observed = None
    return observed == expected.bounds() if observed and observed[0] == expected.bounds()[0] else None
