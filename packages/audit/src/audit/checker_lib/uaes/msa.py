"""UAES U05: measurement system analysis clause checks."""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from audit.checker_lib.excel_agent import rule
from audit.checker_lib.uaes.control_plan import UaesControlPlan, operation_owners
from audit.checker_lib.uaes.excel import Place, UaesExcelAgent, compact
from audit.checker_lib.uaes.resources import capability, combine, control_plan, pgqp1
from audit.checker_lib.uaes.resources import msa as resources
from audit.checker_lib.uaes.scoped_text import read_facts
from audit.checker_lib.uaes.special_characteristics import labelled_number, number_label, parts_in
from audit.contracts import EvidenceSource
from audit.engine.rule_engine import Decision, GuardStop, RuleContext, Sheet, Table


def unable(message: str) -> GuardStop:
    return GuardStop(Decision.UNABLE, message)


def original_name(item: Any) -> str:
    """The name the user uploaded a same-round original under."""
    return str((getattr(item, "file_metadata", None) or {}).get("original_filename") or Path(str(item.file_url)).name)


_MSA, _PGQP1, _CP, _LISTS = "测量系统分析评价", "E12", "控制计划", ("过程特殊特性清单", "T12")


_PART = re.compile(r"(?<![0-9A-Za-z])F[0-9A-Z]{9}(?![0-9A-Za-z])")


# The placeholder list of MSA:1/MSA:2, compared after width folding, spaces removed and case folded.
_PLACEHOLDER_WORDS = (
    *("见附表", "见附件", "待定", "TBD", "NA", "N/A", "—", "-", "/", "同上", "见上", "略", "*", "待补", "后续提供", "XX", "XXXX", "123456"),
    *("#N/A", "#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#NUM!", "#NULL!", "□", "■"),
)


_PLACEHOLDERS = {compact(word) for word in _PLACEHOLDER_WORDS}


# MSA:1: on core fields 1–4 these four are declared "not applicable" marks, not blanks.
_DECLARED_NA = {compact(word) for word in ("/", "N/A", "—", "无")}


# Plan headings: the clause's own words plus the spellings read from UAES plans.
_PLAN_COLUMNS = {
    "序号": ("序号", "no", "no.", "itemno", "item"),
    "零件号": ("零件号", "零件编号", "partno", "partnumber", "适用范围", "项目名", "机种名", "机种", "产品名称", "零件名称"),
    "特性名称": ("测量项目", "测量参数", "测量特性", "特性名称"),
    "量具名称": ("量具名称", "测量工具名称", "测量设备名称", "工具名称", "设备名称", "gaugename", "gagename"),
    "量具编号": ("量具编号", "工具编号", "设备编号", "设备代码", "量具代码", "gaugeno", "gageno"),
    "计划分析类型": ("计划分析类型", "分析类型", "分析方法", "研究类型", "msa类型", "分析项目"),
}


_CORE = ("零件号", "特性名称", "量具名称", "量具编号", "计划分析类型")


_CORE_LABEL = {"零件号": "零件号/适用范围", "特性名称": "特性名称", "量具名称": "量具名称", "量具编号": "量具编号", "计划分析类型": "计划分析类型"}


_ANALYSIS = ("gr&r", "grr", "r&r", "kappa", "cgk", "稳定性", "偏倚", "线性")


_PLAN_END = ("编制", "审核", "批准", "备注")


# Gauge words. Counting (attribute) gauges per MSA:2; variable gauges as spelled in UAES originals.
_COUNTING = ("人工", "目视", "目测", "通止规", "塞规", "塞尺", "综合检具", "检具", "visual", "p/g")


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


_REJECT = ("不", "not", "poor", "unaccept", "reject", "improve", "改进", "改善", "fail", "bad", "需整改")


_CONCLUSION_LABEL = re.compile(r"^(结论|conclusion|conclude|判定|judgement|judgment)")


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


def verdict(text: str) -> str:
    """accept, marginal, reject or unknown for one written conclusion (MSA:1's list of equivalent wordings)."""
    raw = unicodedata.normalize("NFKC", text).casefold()
    words = compact(raw).replace("＆", "&")
    if not words:
        return "unknown"
    if any(term in words for term in _MARGINAL):
        return "marginal"
    if any(term in words for term in _REJECT) or re.search(r"\bng\b", raw):
        return "reject"
    if any(term in words for term in _ACCEPT):
        return "accept"
    return "unknown"


def gauge_family(name: str) -> str | None:
    """The gauge a written name stands for (卡尺, CMM, 塞规 …); None when the name names none of them."""
    words = _c(name)
    found = {canonical for table in (_VARIABLE, _ATTRIBUTE) for canonical, spellings in table.items() if any(spelling in words for spelling in spellings)}
    if "检具" in found and found - {"检具"}:
        found.discard("检具")
    return next(iter(found)) if len(found) == 1 else None


def gauge_kind(name: str) -> str:
    """counting, variable, mixed (written across both kinds: MSA:2 hands it to engineering) or unknown."""
    words = _c(name)
    counting = any(term in words for term in _COUNTING)
    variable = any(spelling in words for spellings in _VARIABLE.values() for spelling in spellings)
    # "通止塞规" reads as a go/no-go gauge or as a combined fixture: written across kinds.
    if ("通止" in words and "通止规" not in words) or "+" in words:
        return "mixed"
    if counting and variable:
        return "mixed"
    return "counting" if counting else "variable" if variable else "unknown"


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


def _same_gauge(left: str, right: str) -> bool:
    a, b = _c(left), _c(right)
    if not a or not b:
        return False
    if a == b:
        return True
    fa, fb = gauge_family(left), gauge_family(right)
    return fa is not None and fa == fb


@dataclass
class Report:
    """One analysis report (a GR&R report, a Kappa/attribute study or a Cg/Cgk sheet) of one MSA original."""

    kind: str  # GRR, Kappa, Attr (counting study without a Kappa value), Cgk
    item: Any
    where: str
    parts: set[str] = field(default_factory=set)
    names: list[str] = field(default_factory=list)
    numbers: list[str] = field(default_factory=list)
    characteristic: str = ""
    studied: tuple[str, ...] = ()
    limits: tuple[str, ...] = ()
    subject_codes: frozenset[str] = frozenset()
    study_cells: tuple = ()
    text: str = ""
    title: str = ""
    conclusions: list[str] = field(default_factory=list)
    grr: Decimal | None = None
    ndc: Decimal | None = None
    kappas: list[Decimal] = field(default_factory=list)
    overall: list[Decimal] = field(default_factory=list)
    signature: tuple = ()
    place: Any = None
    # Separately anchored conclusion and metric evidence.
    result_cells: tuple = ()
    dimension_units: frozenset[str] = frozenset()
    supports: dict[str, list[str]] = field(default_factory=dict)
    pdf_evidence: list[EvidenceSource] = field(default_factory=list)

    @property
    def file(self) -> str:
        return original_name(self.item)

    @property
    def label(self) -> str:
        return f"《{self.file}》{self.where}"

    def named(self, gauge: str) -> bool:
        return any(_same_gauge(gauge, name) for name in self.names)


@dataclass
class PlanRow:
    item: Any
    sheet: str
    row: int
    values: dict[str, str]
    place: Any = None

    @property
    def gauge(self) -> str:
        return self.values.get("量具名称", "")


_PARAMETER = ("测量参数", "Measure parameter", "Measuring parameter", "特性", "特 性", "Denote Requirement", "标注要求")


_LIMIT = ("参数规格", "Parameter specification")


_UNIT_LABEL = ("测量单位", "测量参数单位", "measurement unit", "unit of measurement")


_LINEAR_UNIT = r"(?:mm|μm|um|毫米|微米)"


def linear_unit(value: str | None) -> str | None:
    unit = _c(value or "")
    return {"mm": "mm", "毫米": "mm", "μm": "μm", "um": "μm", "微米": "μm"}.get(unit)


# A linear specification is evidence only when both endpoints and a unit can
# be read. Never borrow a unit from the other document or from a sibling value.
_MAG = r"(?:\d+(?:\.\d*)?|\.\d+)"


_NOMINAL = rf"([+-]?{_MAG})"


_TOL = rf"(?:±({_MAG})|\+({_MAG})/-({_MAG}))"


_RANGE = re.compile(rf"{_NOMINAL}[-–~至]{_NOMINAL}({_LINEAR_UNIT})?")


_COMBINED = re.compile(rf"{_NOMINAL}{_TOL}({_LINEAR_UNIT})?")


_SINGLE = re.compile(rf"{_NOMINAL}({_LINEAR_UNIT})?")


_SCALE = {"mm": Decimal(1000), "μm": Decimal(1)}


def length_bounds(raw: str, limits: tuple, declared: frozenset[str]):
    """Read one complete length specification in µm; an unbound or conflicting unit is not evidence."""

    def scale(suffix):
        sources = declared | ({linear_unit(suffix)} if suffix else set())
        return _SCALE.get(next(iter(sources))) if len(sources) == 1 else None

    value = _c(raw).replace("−", "-")
    if not limits and (interval := _RANGE.fullmatch(value)):
        factor = scale(interval[3])
        if factor and Decimal(interval[1]) <= Decimal(interval[2]):
            return Decimal(interval[1]) * factor, Decimal(interval[2]) * factor
    if not limits and (both := _COMBINED.fullmatch(value)):
        nominal, symmetric, upper, lower, suffix = both.groups()
        nominal_scale = tol_scale = scale(suffix)
    elif len(limits) == 1 and (single := _SINGLE.fullmatch(value)):
        deviation = _c(limits[0]).strip("()").replace("−", "-")
        # In a standalone field the upper deviation may be written unsigned.
        if "/" in deviation and not deviation.startswith("+"):
            deviation = "+" + deviation
        tol = re.fullmatch(rf"{_TOL}({_LINEAR_UNIT})?", deviation)
        if not tol:
            return None
        nominal, suffix = single.groups()
        symmetric, upper, lower, tol_suffix = tol.groups()
        nominal_scale, tol_scale = scale(suffix), scale(tol_suffix)
    else:
        return None
    if nominal_scale and tol_scale:
        n = Decimal(nominal) * nominal_scale
        return n - Decimal(symmetric or lower) * tol_scale, n + Decimal(symmetric or upper) * tol_scale
    return None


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


_RATINGS = {"accept", "reject", "marginal"}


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


def read_statements(reports: list[Report]) -> dict[tuple[str, str], str]:
    """One optional read per audited original, irrespective of its number of studies."""
    candidates: dict[tuple[str, str], None] = {}
    for report in reports:
        if not isinstance(report, Report):
            continue
        for value in report.conclusions:
            if literal_rating(value) is None:
                candidates["conclusion", value] = None
        roles = (["approval", "correction"] if report.grr is not None and 10 < report.grr <= 30 else []) + (["waiver"] if report.ndc is not None and report.ndc < 5 else [])
        for role in roles:
            for value in report.supports.get(role, []):
                if literal_support(role, value) is None:
                    candidates[role, value] = None
    # Never truncate, split into extra requests, or cite a partial quote.
    if not candidates or len(candidates) > 24:
        return {}
    source_ids = {f"{role}:{i}": (role, value) for i, (role, value) in enumerate(candidates)}
    sources = {key: value for key, (_role, value) in source_ids.items()}
    properties = {}
    for key, (role, _v) in source_ids.items():
        states = _RATINGS if role == "conclusion" else {"documented", "absent"}
        properties[key] = {
            "type": "object",
            "additionalProperties": False,
            "required": ["state", "quote"],
            "properties": {"state": {"type": "string", "enum": sorted(states | {"unknown"})}, "quote": {"type": "string"}},
        }
    try:
        facts = read_facts(
            "uaes_msa_statements",
            sources=sources,
            schema={"type": "object", "additionalProperties": False, "required": list(sources), "properties": properties},
            instructions="各字段独立，不串用。conclusion 只读本次研究结论栏的最终表态：accept 无条件可接受，reject 明确不接受，marginal 明确临界或有条件接受。"
            "前次结果、示例、假设或待批不代表当前表态。注意否定的对象，冲突或无法区分时 unknown。approval 指客户确已批准，correction 指有具体整改说明（不要求已完成），"
            "waiver 指明确写明的公差带豁免。documented 表示本次该材料明确载明；absent 表示明确没有；只有申请、条件、历史信息或不确定则 unknown。"
            "每个 quote 须原样返回该字段的完整值，包括条件和限定，不得摘词。",
        )
    except GuardStop as exc:
        if exc.decision != Decision.UNABLE:
            raise
        return {}
    if not isinstance(facts, dict) or set(facts) != set(sources):
        return {}
    result = {}
    for key, (role, text) in source_ids.items():
        fact = facts[key]
        allowed = _RATINGS if role == "conclusion" else {"documented", "absent"}
        if isinstance(fact, dict) and set(fact) == {"quote", "state"} and fact["quote"] == text and isinstance(fact["state"], str) and fact["state"] in allowed:
            result[role, text] = fact["state"]
    return result


def support(report: Report, facts: dict, *roles: str) -> str:
    outcomes = []
    for role in roles:
        values = {literal_support(role, value) or facts.get((role, value), "unknown") for value in report.supports.get(role, [])}
        if values:
            outcomes.append(next(iter(values)) if len(values) == 1 else "unknown")
    if "documented" in outcomes:
        return "documented"
    if "unknown" in outcomes or (len(outcomes) < len(roles) and str(report.item.file_url).lower().endswith(".pdf")):
        return "unknown"
    return "absent"


class UaesMsa(UaesExcelAgent):
    """Apply row scope, anchored GR&R conclusions, and same-part fallback-list coverage."""

    DOCUMENT_MODULE = resources

    EXTRA_RESOURCE = combine(resources.DOCUMENT, pgqp1.DOCUMENT, control_plan.DOCUMENT)

    @staticmethod
    def below(sheet: Sheet, aliases: tuple[str, ...]) -> list[str]:
        """Values written in the cell under each label cell (a header row over its value row)."""
        wanted = {compact(alias) for alias in aliases}
        rows, columns = UaesExcelAgent.extent(sheet)
        values = []
        for cell in sheet.scan_non_empty(row_min=1, row_max=rows, col_min=1, col_max=columns):
            if compact(cell.value()) not in wanted:
                continue
            merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, cell.row_index, cell.col_index)
            value = sheet.cell((merged.max_row if merged else cell.row_index) + 1, cell.col_index).value()
            if str(value or "").strip():
                values.append(str(value).strip())
        return values

    def plan_part(self, ctx: RuleContext, plan) -> str | None:
        """The one part number the same-round control plan states; None when it is not legible."""
        with self.reading(ctx, plan, control_plan):
            agent = UaesControlPlan(plan, self.rule)
            assert agent._rule_resource is not None
            try:
                return agent.part_number(RuleContext(None, ctx.workbook, agent._rule_resource))
            except GuardStop:
                return None

    def only(self, kind: str, label: str):
        files = self.batch_files(kind)
        if not files:
            return None
        if len(files) > 1:
            raise unable(f"同批次有多份{label}，尚不能确定按哪一份核对。")
        return files[0]

    def grid(self, ctx: RuleContext, ws: Any) -> dict[tuple[int, int], str]:
        """Every written cell of a sheet as text. A formula error elsewhere on the sheet (a scratch area) is plain text
        here, not an unreadable fact of the clause; the cells a basis relies on are cited on their own."""
        rows, columns = self.extent(Sheet(ctx, ws))
        found = {}
        for r, values in enumerate(ws.iter_rows(min_row=1, max_row=rows, max_col=columns, values_only=True), 1):
            for c, value in enumerate(values, 1):
                if text := _text(value):
                    found[(r, c)] = text
        return found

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
        return item is self.audit_file or getattr(item, "audit_id", None) == self.audit_file.audit_id

    def suite(self) -> list[Any]:
        """This file and the same-round MSA originals, in file order (by the uploaded file name)."""
        return sorted([self.audit_file, *self.batch_files(_MSA)], key=lambda item: original_name(item))

    def workbook_of(self, ctx: RuleContext, item: Any):
        """The workbook of `item` read under the MSA resource; this file's own workbook for itself."""
        if self.mine(item):
            from contextlib import nullcontext

            return nullcontext(ctx)
        return self.reading(ctx, item, resources)

    def scanned(self, item: Any) -> list[int]:
        if not str(item.file_url).lower().endswith(".pdf"):
            return []
        import fitz

        with fitz.open(str(item.file_url)) as document:
            return [page.number + 1 for page in document if not page.get_text().strip() or any(abs(fitz.Rect(image["bbox"]) & page.rect) >= 0.8 * abs(page.rect) for image in page.get_image_info())]

    @staticmethod
    def plan_headers(grid: dict) -> list[tuple[int, dict[str, int]]]:
        found = []
        for row in sorted({r for r, _column in grid}):
            columns: dict[str, int] = {}
            for (r, column), text in sorted(grid.items()):
                if r != row:
                    continue
                words = _c(text)
                for name, aliases in _PLAN_COLUMNS.items():
                    if name in columns:
                        continue
                    if name == "序号":
                        if words in aliases:
                            columns[name] = column
                            break
                        continue
                    if name == "量具名称" and any(term in words for term in ("编号", "代码")):
                        continue
                    if any(alias in words for alias in aliases):
                        columns[name] = column
                        break
            if "量具名称" in columns and "特性名称" in columns:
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
                    for ws in ctx.workbook.worksheets:
                        report = self.sheet_report(ctx, item, ws)
                        if report is not None:
                            found.append(report)
                cache[key] = found
        return cache[key]

    def all_reports(self, ctx: RuleContext) -> list[Report]:
        return [report for item in self.suite() for report in self.reports_of(ctx, item)]

    @rule("MSA计划表五类核心字段与控制计划量具覆盖")
    def rule_1(self, ctx: RuleContext):
        rows, tables = self.plans(ctx, self.audit_file)
        if not tables:
            if pages := self.scanned(self.audit_file):
                raise unable(f"原件第{'、'.join(map(str, pages))}页没有文字层（扫描件），尚不能确认本文件是否含测量系统分析计划表，需人工复核。")
            return "NA", "不适用：本文件不含测量系统分析计划表（没有同时含量具名称类与测量项目/测量参数/测量特性类列头的清单表），本条判定对象不在本文件。"
        problems, notes = [], []
        for table in tables:
            missing = [label for name, label in _CORE_LABEL.items() if name not in table["columns"]]
            if missing:
                problems.append(f"计划表“{table['sheet']}”没有{'、'.join(missing)}列（该核心字段在每一行均为空）")
            if "序号" not in table["columns"]:
                problems.append(f"计划表“{table['sheet']}”没有序号/NO列")
        if not rows:
            return "NG", "测量系统分析计划表没有任何有效行。"
        for row in rows:
            where = self.named(row.place) if row.place is not None else f"“{row.sheet}”第{row.row}行"
            if "序号" in row.values and not row.values["序号"]:
                problems.append(f"{where}序号/NO为空")
            for name in _CORE:
                if name not in row.values:
                    continue
                value = _c(row.values[name])
                label = _CORE_LABEL[name]
                if not value:
                    problems.append(f"{where}{label}为空")
                elif name == "计划分析类型":
                    if value in _PLACEHOLDERS or value in _DECLARED_NA:
                        problems.append(f"{where}计划分析类型填的是占位词“{row.values[name]}”")
                    elif not any(term in value for term in _ANALYSIS):
                        problems.append(f"{where}计划分析类型“{row.values[name]}”未写明GR&R、Kappa、Cgk、稳定性、偏倚、线性中的任一种")
                elif value in _PLACEHOLDERS and value not in _DECLARED_NA:
                    problems.append(f"{where}{label}填的是占位词“{row.values[name]}”")
            if row.values.get("_extra"):
                notes.append(f"{where}{row.values['_extra']}为空")
        coverage, skipped = self.cp_coverage(ctx, rows)
        if coverage:
            problems.append(coverage)
        hint = ("；提示：" + "；".join(notes[:3]) + ("等" if len(notes) > 3 else "") + "（非核心字段，不影响结论）") if notes else ""
        if skipped:
            hint += f"；提示：控制计划中以下测量技术未纳入量具覆盖核对（不是本条所列可变数据量具或计数型专用检具，或属全自动设备/破坏性化学、金相试验）：{'、'.join(skipped[:8])}"
        if problems:
            return "NG", "；".join(problems[:6]) + ("等" if len(problems) > 6 else "") + "。" + hint
        return "PASS", f"测量系统分析计划表全部{len(rows)}个有效行的序号及五类核心字段均已填写，计划分析类型明确，控制计划中的量具均有对应行。" + hint

    def cp_coverage(self, ctx: RuleContext, rows: list[PlanRow]) -> tuple[str, list[str]]:
        """(the control plan gauges without a plan row, the techniques left out of the coverage check)."""
        plans = self.batch_files(_CP)
        if not plans:
            return "", ["（同批次没有控制计划，未核对覆盖）"]
        techniques: dict[str, str] = {}
        for plan in plans:
            with self.reading(ctx, plan, control_plan):
                for sheet in Table(ctx).find_sheets("控制计划", on_missing=Decision.IGNORE):
                    try:
                        section = sheet.section("控制计划区")
                    except GuardStop:
                        continue
                    for row in section.rows("评价测量技术"):
                        text = _text(row.value("评价测量技术"))
                        if text:
                            techniques.setdefault(text, original_name(plan))
        if not techniques:
            raise unable("同批次控制计划未读到“评价测量技术”列内容，尚不能核对计划表的量具覆盖，需人工复核。")
        planned = {gauge_family(row.gauge) or _c(row.gauge) for row in rows}
        missing, skipped = [], []
        for technique in techniques:
            words = _c(technique)
            if any(term in words for term in ("金相", "化学", "光谱", "自动", "传感", "设备参数")):
                skipped.append(technique)
                continue
            families = {canonical for table in (_VARIABLE, _ATTRIBUTE) for canonical, spellings in table.items() if any(spelling in words for spelling in spellings)}
            if "检具" in families and families - {"检具"}:
                families.discard("检具")
            if not families:
                skipped.append(technique)
                continue
            for family in sorted(families):
                if family not in planned and family not in missing:
                    missing.append(family)
        if missing:
            return f"控制计划“测量技术/评价方法”列使用的{'、'.join(missing)}在测量系统分析计划表中没有对应行", skipped
        return "", skipped

    def suite_plan(self, ctx: RuleContext) -> tuple[list[PlanRow], Any, list[str]]:
        """(the union of the suite's plan rows, the suite's main file, files whose plan pages are scanned)."""
        rows: list[PlanRow] = []
        main, scanned = None, []
        seen: dict[tuple, PlanRow] = {}
        for item in self.suite():
            found, tables = self.plans(ctx, item)
            if tables and main is None:
                main = item
            if not tables and self.scanned(item):
                scanned.append(original_name(item))
            for row in found:
                key = (_c(row.values.get("序号")), _c(row.gauge))
                if key not in seen:
                    seen[key] = row
                    rows.append(row)
        return rows, main or self.suite()[0], scanned

    @staticmethod
    def checked(report: Report) -> str:
        """What was actually read and checked on a passing report, in the report's own terms."""
        said = "；".join(report.conclusions)
        if report.kind == "GRR":
            return f"{report.label}结论“{said}”，%GRR {_fmt(report.grr)}%，ndc {_fmt(report.ndc)}"
        if report.kind == "Kappa":
            values = report.overall or report.kappas
            which = "总体Kappa" if report.overall else "Kappa值"
            return f"{report.label}结论“{said}”，{which}{'、'.join(_fmt(v) for v in values)}均不低于0.75"
        return f"{report.label}结论“{said}”（计数型分析，没有Kappa值）"

    def file_gauges(self, ctx: RuleContext, item: Any) -> list[str]:
        """The gauges a suite file is about: those its reports name, then the one its file name names."""
        found = [gauge_family(name) or _c(name) for report in self.reports_of(ctx, item) for name in report.names]
        if family := gauge_family(Path(original_name(item)).stem):
            found.append(family)
        return list(dict.fromkeys(found))

    def gauge_file(self, ctx: RuleContext, key: str, wanted: str, main: Any) -> Any:
        """The file a gauge's defect belongs to (MSA:2: the file of that gauge): a file with a report of the wanted
        kind naming it, else a file with any report naming it, else a file named after it, else the suite's main file."""
        suite = self.suite()
        named = lambda report: any((gauge_family(name) or _c(name)) == key for name in report.names)  # noqa: E731
        for test in (
            lambda item: any(report.kind == wanted and named(report) for report in self.reports_of(ctx, item)),
            lambda item: any(named(report) for report in self.reports_of(ctx, item)),
            lambda item: key in self.file_gauges(ctx, item),
        ):
            if hit := next((item for item in suite if test(item)), None):
                return hit
        return main

    def pgqp1_rows(self, ctx: RuleContext, item: Any, *, exact_part: bool = False) -> tuple[list[tuple[int, str, str, str]], set[str], bool]:
        """((row, item, SC value, equipment) of the important-characteristic list, part numbers, whether a PGQP1 sheet exists)."""
        rows, parts, sheets = [], set(), False
        with self.reading(ctx, item, pgqp1):
            for sheet in Table(ctx).find_sheets("PGQP1", on_missing=Decision.IGNORE):
                sheets = True
                parts |= {(value.strip() if exact_part else _c(value).upper()) for value in self.glabel(self.grid(ctx, sheet.ws), capability.PGQP1_PART) if _c(value) not in _PLACEHOLDERS}
                for row in self.section(sheet, "重要特性区").rows("特性项目", "特殊特性", "测量设备"):
                    name, special, gauge = _text(row.value("特性项目")), _text(row.value("特殊特性")), _text(row.value("测量设备"))
                    # A heading repeated on a later page is not a characteristic.
                    if any(term in _c(value) for value in (name, special, gauge) for term in ("characteristics", "items/项目", "sc/特殊特性", "measuringequipment", "对供应商的措施")):
                        continue
                    if name or special or gauge:
                        rows.append((row.row_index, name, special, gauge))
                        self.__dict__.setdefault("_feature_cells", {})[f"PGQP1第{row.row_index}行"] = [(sheet.ws, row.row_index, row.columns[col].header_col) for col in ("特殊特性", "测量设备")]
        return rows, parts, sheets

    @rule("PGQP1重要特性计数型量具的Kappa独立文件")
    def rule_3(self, ctx: RuleContext):
        plans = self.batch_files(_PGQP1)
        if not plans:
            self.need("采购件质量计划（PGQP1）")
            return "NG", "同批次没有包含PGQP1表的《采购件质量计划》文件。"
        if len(plans) > 1:
            raise unable("同批次有多份采购件质量计划，尚不能确定按哪一份核对，需人工复核。")
        rows, parts, sheets = self.pgqp1_rows(ctx, plans[0])
        if not sheets:
            return "NG", "同批次《采购件质量计划》中没有PGQP1表。"
        counting, mixed = [], []
        for row, name, special, gauge in rows:
            kind = gauge_kind(gauge)
            if kind == "mixed":
                mixed.append(f"第{row}行“{name}”测量设备“{gauge}”")
            elif kind == "counting" and any(term in _c(gauge) for term in ("通止规", "塞规", "塞尺", "检具")):
                counting.append((row, name, special, gauge))
        if not counting:
            if mixed:
                raise unable("PGQP1" + "；".join(mixed[:3]) + "写法无法判定是否属计数型，移交工程裁定。")
            return "PASS", "PGQP1重要特性中没有通止规、塞规、塞尺等计数型量具项目，本条无判定对象。"
        if len(parts) != 1:
            raise unable(f"采购件质量计划PGQP1的零件号未能唯一读取（读到：{'、'.join(sorted(parts)) or '无'}），尚不能确认同零件号的Kappa文件，需人工复核。")
        part = next(iter(parts))
        kappas = [report for report in self.all_reports(ctx) if report.kind == "Kappa"]
        missing = []
        for row, name, special, gauge in counting:
            same = [report for report in kappas if part in {p.upper() for p in report.parts}]
            covered = [report for report in same if any(term and term in report.text for term in (_c(name), _c(special)))]
            if not covered:
                if not kappas:
                    why = "同批次没有Kappa研究"
                elif not same:
                    why = f"同批次没有零件号为{part}的Kappa研究"
                else:
                    why = f"零件号为{part}的Kappa研究（{'、'.join(r.label for r in same[:3])}）没有载明该特性"
                missing.append(f"PGQP1第{row}行“{name}”（{special}）使用{gauge}，{why}")
        tail = ("；另有" + "；".join(mixed[:2]) + "写法无法判定是否属计数型，移交工程裁定") if mixed else ""
        if missing:
            self.need("Kappa报告", part=part)
            return "NG", "；".join(missing[:4]) + ("等" if len(missing) > 4 else "") + "。" + tail
        if mixed:
            raise unable("PGQP1" + "；".join(mixed[:3]) + "写法无法判定是否属计数型，移交工程裁定，需人工复核。")
        return "PASS", f"PGQP1重要特性中{len(counting)}个计数型量具项目均有同零件号{part}、载明所判特性的Kappa研究。"

    @rule("控制计划出货检验/GP12人为检测的Kappa独立文件")
    def rule_4(self, ctx: RuleContext):
        plans = self.batch_files(_CP)
        if not plans:
            self.need("控制计划")
            return "NG", "同批次没有《控制计划》。"
        results = []
        for plan in plans:
            results.append(self.human_checks(ctx, plan))
        status = "NG" if any(s == "NG" for s, _r in results) else "UNABLE" if any(s == "UNABLE" for s, _r in results) else "PASS"
        reason = "；".join(f"《{original_name(plan)}》：{r}" for plan, (s, r) in zip(plans, results) if s == status or status == "PASS")
        if status == "UNABLE":
            raise unable(reason)
        return status, reason

    def human_checks(self, ctx: RuleContext, plan: Any) -> tuple[str, str]:
        manual, read, named = [], 0, False
        with self.reading(ctx, plan, control_plan):
            for sheet in Table(ctx).find_sheets("控制计划", on_missing=Decision.IGNORE):
                try:
                    section = sheet.section("控制计划区")
                    columns = section.columns(optional=("工序名称",))
                except GuardStop:
                    continue
                rows = list(section.rows("评价测量技术"))
                if not rows:
                    continue
                read += len(rows)
                if "工序名称" not in columns:
                    continue
                named = True
                owners = operation_owners(sheet, columns["工序名称"].header_col, range(rows[0].row_index, rows[-1].row_index + 1), set())
                for row in rows:
                    names, method = owners.get(row.row_index, ()), _text(row.value("评价测量技术"))
                    outgoing = [name for name in names if any(term in _c(name) for term in ("出货检验", "gp12"))]
                    if outgoing and any(term in _c(method) for term in _HUMAN):
                        manual.append((outgoing[0], method, row.row_index, len(names) > 1))
        if not read:
            return "UNABLE", "控制计划中未读到评价测量技术行，尚不能确认出货检验/GP12工序是否有人为检测"
        if not named:
            return "UNABLE", "控制计划缺工序名称列，属文件结构问题，不能当作没有出货检验工序"
        if not manual:
            return "PASS", "提示：本批次控制计划未发现出货检验/GP12工序，或该类工序没有人工、目视、目测等人为检测方法（客观无检测对象，按条文判通过）"
        try:
            part = self.plan_part(ctx, plan)
        except GuardStop:
            part = None
        if part is None:
            return "UNABLE", "控制计划未能读出唯一的零件号，尚不能确认同零件号的Kappa文件"
        kappas = [report for report in self.all_reports(ctx) if report.kind == "Kappa" and part in {p.upper() for p in report.parts}]
        traced, open_ = [], []
        for operation, method, row, between in manual:  # type: ignore[assignment]
            exact = [r for r in kappas if any(_c(name) == "综合检具" or _c(name) == _c(method) for name in r.names)]
            if exact:
                continue
            accepted = [r for r in kappas if all(verdict(c) == "accept" for c in r.conclusions) and r.conclusions]
            by_operation = [r for r in accepted if any(term in _c(r.title) for term in ("出货", "gp12", "终检"))]
            if by_operation:
                traced.append((row, method, by_operation[0].label))
                continue
            if between:
                open_.append(f"第{row}行“{method}”位于两个工序名称之间且原件没有分隔线，尚不能确定是否属于“{operation}”")
                continue
            self.need("Kappa报告", part=part)
            return "NG", f"控制计划第{row}行“{operation}”采用“{method}”，同批次没有零件号为{part}、量具名称相同或为综合检具、或能对应到该工序检验人员的Kappa独立文件"
        if open_:
            return "UNABLE", "；".join(open_[:3])
        trace = ""
        if traced:
            rows_ = "、".join(f"第{row}行“{method}”" for row, method, _label in traced[:4]) + (f"等{len(traced)}行" if len(traced) > 4 else "")
            trace = f"；留痕提示：{rows_}由{traced[0][2]}覆盖（报告标题指向出货检验/GP12检验人员，与工序名未逐字一致）"
        return "PASS", "控制计划出货检验/GP12的人为检测均有同零件号的Kappa文件覆盖" + trace

    @rule("Cg/Cgk评定区两个指数均不低于1.33")
    def rule_5(self, ctx: RuleContext):
        name = original_name(self.audit_file)
        groups, requirement, judged, places = self.cgk_blocks(ctx)
        header = any(term in _c(name) for term in ("cgk", "能力指数", "capabilityindex")) or bool(groups)
        if not groups and self.pdf_mentions("Cgk"):
            raise unable("PDF原件文字层提到Cgk，检查程序尚不能从PDF读出Cg/Cgk评定区，需人工复核。")
        if not header:
            if pages := self.scanned(self.audit_file):
                raise unable(f"原件第{'、'.join(map(str, pages))}页没有文字层，尚不能确认是否含Cg/Cgk评定区，需人工复核。")
            return "NA", "不适用：本文件不是含Cg/Cgk评定区的测量能力报告（文件名与表头均无Cgk、能力指数、Capability Index）。"
        if not groups:
            return "NG", f"《{name}》属Cg/Cgk测量能力报告，但未找到同一评定区内的Cg与Cgk实测值。"
        threshold = Decimal("1.33")
        notes = []
        if requirement:
            other = [value for value in requirement if value != threshold]
            if other:
                raise unable(f"文件自带要求行的阈值为{'、'.join(map(str, other))}，与1.33不同，登记冲突交客户裁决。")
        failures = []
        for index, (cg, cgk, where) in enumerate(groups, 1):
            ctx.record_execution()
            if cg is None or cgk is None:
                failures.append(f"{where}评定区只有{'Cgk' if cg is None else 'Cg'}一个指数有实测值（另一个为空、只有标签或公式未算出）")
                continue
            low = [f"{label}={_fmt(value)}" for label, value in (("Cg", cg), ("Cgk", cgk)) if value < threshold]
            if low:
                failures.append(f"{where}{'、'.join(low)}，低于1.33")
        ok = not failures
        if judged is not None and judged != ok:
            notes.append(f"登记冲突：文件“测量系统是否合适”栏标“{'是' if judged else '否'}”，与实测值{'不' if judged else ''}达标矛盾，以实测值为准")
        tail = ("；" + "；".join(notes)) if notes else ""
        if failures:
            return "NG", "；".join(failures) + "。" + tail
        values = "；".join(f"{where}Cg={_fmt(cg)}、Cgk={_fmt(cgk)}" for cg, cgk, where in groups)
        return "PASS", f"{values}，均不低于1.33。" + tail

    def cgk_blocks(self, ctx: RuleContext):
        """([(Cg, Cgk, where)], thresholds on the file's own requirement line, the 是否合适 mark or None, places)."""
        groups: list[Any]
        requirement: list[Any]
        groups, requirement, judged = [], [], None
        if str(self.audit_file.file_url).lower().endswith(".pdf"):
            return groups, requirement, judged, []
        for ws in ctx.workbook.worksheets:
            grid = self.grid(ctx, ws)
            cgs: list[Any]
            cgks: list[Any]
            cgs, cgks = [], []
            for (row, column), text in sorted(grid.items()):
                word = _c(text)
                if re.fullmatch(r"cg=?", word) or re.fullmatch(r"cgk=?", word):
                    value = next((Decimal(_c(v)) for _col, v in self.right(grid, row, column, gap=6) if re.fullmatch(r"-?\d+(\.\d+)?", _c(v))), None)
                    (cgks if word.startswith("cgk") else cgs).append((row, column, value))
                elif "要求" in word and "cg" in word:
                    requirement.extend(Decimal(n) for n in re.findall(r"\d+\.\d+", _text(text)))
                elif "是否合适" in word:
                    marks = self.right(grid, row, column, gap=8)
                    for index, (col, value) in enumerate(marks):  # type: ignore[assignment]
                        if _c(value).startswith(("是", "yes")) and index and _c(marks[index - 1][1]) in ("x", "√", "✓", "✔", "×", "■", "☑") and marks[index - 1][0] == col - 1:
                            judged = True
                        if _c(value).startswith(("否", "no")) and index and _c(marks[index - 1][1]) in ("x", "√", "✓", "✔", "×", "■", "☑") and marks[index - 1][0] == col - 1:
                            judged = False
            used = set()
            for row, column, cg in cgs:
                pair = next(((r, c, v) for r, c, v in cgks if (r, c) not in used and 0 <= r - row <= 5), None)
                if pair is not None:
                    used.add(pair[:2])
                where = self.named(Place.of(f"“{ws.title}”第{row}行", ws, row, column))
                groups.append((cg, pair[2] if pair else None, where))
            for r, c, v in cgks:
                if (r, c) not in used:
                    groups.append((None, v, self.named(Place.of(f"“{ws.title}”第{r}行", ws, r, c))))
        return groups, requirement, judged, []

    def list_rows(self, ctx: RuleContext, item: Any) -> list[tuple[str, str, str, str, str]] | None:
        """(where, part numbers written, characteristic, measuring equipment) of each row of a spreadsheet special
        characteristic list; None when the list has no measuring equipment column (or is not a spreadsheet).

        The equipment heading may be English and Chinese in one cell ("Measuring Equipment/测量设备") over a
        two-row heading; the rows start below the heading's merged area."""
        if str(item.file_url).lower().endswith(".pdf"):
            return None
        found: list[tuple[str, str, str, str, str]] = []
        located = False
        with self.reading(ctx, item, resources):
            for ws in ctx.workbook.worksheets:
                grid = self.grid(ctx, ws)
                for (row, column), text in sorted(grid.items()):
                    if row > 12 or not any(term in _c(text) for term in ("测量设备", "measuringequipment", "检测设备", "测量工具", "量具")):
                        continue
                    if any(term in _c(text) for term in ("能力", "capability")):
                        continue
                    heads = {c: _c(t) for (r, c), t in grid.items() if r == row}
                    name_col = next((c for c, t in sorted(heads.items()) if any(term in t for term in ("特殊特性名称", "sppcname", "特性名称", "特性描述"))), None)
                    value_col = next((c for c, t in sorted(heads.items()) if any(term in t for term in ("特性值", "规格", "公差"))), None)
                    part_col = next((c for c, t in sorted(heads.items()) if any(term in t for term in ("零件号", "件号", "partno", "/code"))), None)
                    if name_col is None:
                        continue
                    located = True
                    bottom = row
                    for range_ in ws.merged_cells.ranges:
                        if range_.min_row == row and range_.min_col in heads:
                            bottom = max(bottom, range_.max_row)
                    last = max(r for r, _c2 in grid)
                    for r in range(bottom + 1, last + 1):
                        # The table ends at its sign-off or remark line ("备注：内部过程特性符号" is a legend, not a row).
                        if any(_c(grid[(rr, c)]).startswith(marker) for rr, c in grid if rr == r for marker in _PLAN_END):
                            break
                        name = grid.get((r, name_col), "")
                        value = grid.get((r, value_col), "") if value_col else ""
                        # A legend line under the table (a symbol explained, no value, part or equipment) is not a row.
                        if not (name or value) or not (value or grid.get((r, column)) or (part_col and grid.get((r, part_col)))):
                            continue
                        where = f"清单“{ws.title}”第{r}行"
                        self.__dict__.setdefault("_feature_cells", {})[where] = [(ws, r, c) for c in (name_col, value_col, column) if c]
                        found.append((where, grid.get((r, part_col), "") if part_col else "", name, value, grid.get((r, column), "")))
                    break
        return found if located else None

    @staticmethod
    def characteristic_match(name: str, requirement: str, report: Report, *, unique_name: bool, unique_requirement: bool) -> bool | None:
        """Compare an explicitly labelled study parameter, not numbers anywhere on the sheet.
        Different nominal dimensions or different Rz limits exclude coverage. Equal numbers
        alone cannot identify a feature; unresolved specs and duplicate identities stay open."""
        written = {_c(v) for v in report.studied if _c(v) and _c(v) not in _PLACEHOLDERS}
        if not written:
            return None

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

    def landed(self, source: str, items: list, defects: list[tuple[str, Any]], gauges: dict, mixed: list[str]) -> tuple[str, str]:
        """This file's MSA:6 outcome: (status, reason)."""
        own = [text for text, landing in defects if self.mine(landing)]
        elsewhere = sorted({original_name(landing) for _text_, landing in defects if not self.mine(landing)})
        tail = f"；另有套件级缺陷落在《{'》《'.join(elsewhere)}》，不在本文件重复计入" if elsewhere else ""
        if own:
            return "NG", "；".join(own[:5]) + ("等" if len(own) > 5 else "") + tail + "。"
        if mixed:
            return "UNABLE", "；".join(mixed[:4]) + "，需人工复核。"
        if defects:
            return "UNABLE", f"套件缺陷落在《{'》《'.join(elsewhere)}》，不在本文件重复计入；条文未指定其他文件的结论，不能据此记通过。"
        return "PASS", f"{source}全部{len(items)}项特殊特性对应的{len(gauges)}种量具均有零件匹配、写明所判特性且结论合格的分析报告。"

    def plans(self, ctx: RuleContext, item: Any) -> tuple[list[PlanRow], list[dict]]:
        """(rows, tables) of every MSA plan table in `item`: a list whose heading row names a gauge and a characteristic."""
        rows: list[PlanRow] = []
        tables: list[dict] = []
        with self.workbook_of(ctx, item):
            for ws in ctx.workbook.worksheets:
                grid = self.grid(ctx, ws)
                for header, columns in self.plan_headers(grid):
                    table = {"sheet": ws.title, "header": header, "columns": columns, "item": item, "extra": {}}
                    tables.append(table)
                    last_row = max((r for r, _c in grid), default=header)
                    headings = {c: grid[(header, c)] for r, c in grid if r == header}
                    table["extra"] = {c: text for c, text in headings.items() if c not in columns.values() and "备注" not in _c(text)}
                    for row in range(header + 1, last_row + 1):
                        first = next((grid[(row, c)] for c in sorted(c for r, c in grid if r == row)), "")
                        if any(_c(first).startswith(marker) for marker in _PLAN_END):
                            break
                        values = {name: grid.get((row, column), "") for name, column in columns.items()}
                        # A serial number alone is preprinted stock, but even a remark or date
                        # on that row is evidence of actual use and keeps the row in scope.
                        if not any(r == row and c != columns.get("序号") for r, c in grid):
                            continue
                        values["_extra"] = "；".join(f"{_text(headings[c])}" for c in table["extra"] if not grid.get((row, c)))
                        place = Place.of(f"“{ws.title}”第{row}行", ws, row, columns.get("量具名称") or columns.get("序号") or 1) if self.mine(item) else None
                        rows.append(PlanRow(item, ws.title, row, values, place))
        return rows, tables

    def list_part_heading(self, ctx: RuleContext, item: Any) -> bool:
        """Whether the part column `list_rows` reads in this special characteristic list is headed as a combined name and code."""
        if str(item.file_url).lower().endswith(".pdf"):
            return False
        headings = []
        with self.reading(ctx, item, resources):
            for ws in ctx.workbook.worksheets:
                grid = self.grid(ctx, ws)
                for (row, _column), text in sorted(grid.items()):
                    equipment = any(term in _c(text) for term in ("测量设备", "measuringequipment", "检测设备", "测量工具", "量具"))
                    if row <= 12 and equipment and not any(term in _c(text) for term in ("能力", "capability")):
                        # The written heading keeps its line breaks ("产品名称/零件号\nName / Code"); the grid joins them.
                        heads = [str(ws.cell(r, c).value) for (r, c), t in sorted(grid.items()) if r == row and any(term in _c(t) for term in ("零件号", "件号", "partno", "/code"))]
                        headings += heads[:1]
                        break
        return bool(headings) and number_label(headings[0], combined=True) and not number_label(headings[0])

    def coverage(self, ctx: RuleContext, items: list[tuple[str, str, str, str]], parts: list[str], main: Any) -> tuple[list[tuple[str, Any]], dict[str, list[str]], list[str]]:
        """Align each source row to the same part, gauge and characteristic, then allocate its defect once."""
        everything = self.all_reports(ctx)
        scanned = any(self.scanned(i) for i in self.suite())
        defects, unresolved = [], []
        gauges: dict[str, list[str]] = {}
        keys = [(part, gauge_family(gauge) or _c(gauge)) for (_where, _name, _requirement, gauge), part in zip(items, parts)]
        names = Counter((key, _c(item[1])) for key, item in zip(keys, items))
        specs = Counter((key, _spec_identity(item[2])) for key, item in zip(keys, items))
        for (where, name, requirement, gauge), (part, family) in zip(items, keys):
            desc = f"{where}“{name}（{requirement}）”"
            if not _c(gauge) or _c(gauge) in _PLACEHOLDERS:
                if self.mine(main):
                    for cell in self.__dict__.get("_feature_cells", {}).get(where, ()):
                        self.cite(*cell)
                defects.append((f"{desc}没有对应的测量设备/量具", main))
                continue
            gauges.setdefault(family, []).append(desc)
            kind = gauge_kind(gauge)
            if kind == "mixed":
                unresolved.append(f"{desc}测量设备“{gauge}”跨计数型与计量型")
                continue
            named = [r for r in everything if r.named(gauge)]
            # A report citing several part codes is not unambiguously a study of this part.
            # Unknown identity is not a mismatch. A number found only in body text cannot identify a study.
            same = [r for r in named if r.subject_codes == {part}]
            unbound = [r for r in named if not r.subject_codes or (len(r.subject_codes) > 1 and part in r.subject_codes)]
            if kind == "unknown":
                unresolved.append(f"{desc}“{gauge}”的系统级评价记录尚不能识别，不能以未读到GR&R报告代替")
                continue
            kinds = ("Kappa", "Attr", "GRR") if kind == "counting" else ("GRR",)
            key = (part, family)
            matches = [
                (r, self.characteristic_match(name, requirement, r, unique_name=names[key, _c(name)] == 1, unique_requirement=specs[key, _spec_identity(requirement)] == 1))
                for r in same
                if r.kind in kinds
            ]
            confirmed = [r for r, match in matches if match is True]
            if not confirmed:
                if not part or any(r.kind in kinds for r in unbound) or scanned:
                    unresolved.append(f"{desc}有未能定位件号的同量具报告或套件扫描页，不能断言缺件")
                    continue
                if any(match is None for _r, match in matches):
                    unresolved.append(f"{desc}未能与“{gauge}”报告所写特性唯一对齐")
                    continue
                landing = next((r.item for r in same), None)
                if landing is None:
                    landing = self.gauge_file(ctx, family, kinds[0], main)
                observed = "、".join(dict.fromkeys(v for report, _ in matches for v in report.studied))
                detail = f"（报告实写：{observed}）" if observed else ""
                if self.mine(landing):
                    for cell in self.__dict__.get("_feature_cells", {}).get(where, ()):
                        self.cite(*cell)
                    for r, _ in matches:
                        for cell in r.study_cells:
                            self.cite(*cell)
                defects.append((f"{desc}没有零件号{part}、量具“{gauge}”及该特性均匹配的{'或'.join(kinds)}报告{detail}", landing))
                continue
            for r in confirmed:
                if self.mine(r.item):
                    for cell in self.__dict__.get("_feature_cells", {}).get(where, ()):
                        self.cite(*cell)
                    for cell in r.study_cells:
                        self.cite(*cell)
                outcomes = [verdict(v) for v in r.conclusions]
                if "reject" in outcomes:
                    defects.append((f"{desc}对应的{r.label}结论不合格", r.item))
                elif (
                    not outcomes
                    or any(v != "accept" for v in outcomes)
                    or self.check_report(r) is not None
                    or (r.kind == "GRR" and ((r.grr is not None and r.grr > 10) or (r.ndc is not None and r.ndc < 5)))
                ):
                    # MSA:6 borrows MSA:2's matching key; an index conflicting with an acceptable conclusion
                    # is not an unconditional NG under this clause.
                    unresolved.append(f"{desc}对应的{r.label}未能确定合格结论")
        if not defects and not unresolved:
            for verified in gauges.values():
                for _ in verified:
                    ctx.record_execution()  # The returned coverage established a matching qualified study.
        return defects, gauges, unresolved

    @rule("特殊特性量具的分析报告覆盖与结论")
    def rule_6(self, ctx: RuleContext):
        plans = self.batch_files(_PGQP1)
        plan, main, _scanned = self.suite_plan(ctx)
        if plans:
            if len(plans) > 1:
                raise unable("同批次有多份采购件质量计划，尚不能确定按哪一份核对，需人工复核。")
            if self.scanned(plans[0]):
                raise unable("采购件质量计划含扫描页，未能确认所需特殊特性范围。")
            rows, parts, sheets = self.pgqp1_rows(ctx, plans[0], exact_part=True)
            if not sheets:
                return "NG", "同批次《采购件质量计划》中没有PGQP1表，无法取得特殊特性。"
            if len(parts) != 1:
                raise unable(f"采购件质量计划PGQP1的零件号未能唯一读取（读到：{'、'.join(sorted(parts)) or '无'}），尚不能按零件号匹配报告，需人工复核。")
            part = next(iter(parts))
            items = [(f"PGQP1第{row}行", name, special, gauge) for row, name, special, gauge in rows if _c(special)]
            if not items:
                raise unable("PGQP1特殊特性列没有内容，不能按空范围通过，需人工复核。")
            status, reason = self.landed("PGQP1", items, *self.coverage(ctx, items, [part] * len(items), main))
            if status == "UNABLE":
                raise unable(reason)
            return status, reason
        lists = [item for kind in _LISTS for item in self.batch_files(kind)]
        if not lists:
            raise unable("同批次既没有PGQP1，也没有特殊特性清单，没有可取特殊特性的来源，需人工复核。")
        if len(lists) > 1:
            raise unable(f"同批次未提交PGQP1，回退的特殊特性清单有{len(lists)}份，尚不能确定按哪一份核对，需人工复核。")
        found = self.list_rows(ctx, lists[0])
        name = original_name(lists[0])
        if found is None:
            raise unable(f"同批次未提交PGQP1，回退特殊特性清单《{name}》；未能在清单中定位测量设备栏，检查程序不能按“特性→量具”对齐，需人工复核。")
        if not found:
            raise unable(f"同批次未提交PGQP1，回退特殊特性清单《{name}》没有读到特性行，不能按空范围通过，需人工复核。")
        source = f"特殊特性清单《{name}》"
        planned = {row.values["零件号"].strip() for row in plan if row.values.get("零件号") and _c(row.values["零件号"]) not in _PLACEHOLDERS | _DECLARED_NA}
        local_plan, _tables = self.plans(ctx, self.audit_file)
        local_parts = {row.values["零件号"].strip() for row in local_plan if row.values.get("零件号") and _c(row.values["零件号"]) not in _PLACEHOLDERS | _DECLARED_NA}
        if len(local_parts) > 1:
            raise unable(f"本文件计划有多个零件号，不能唯一确定{source}的适用范围。")
        candidates = local_parts or planned
        own_part = next(iter(candidates)) if len(candidates) == 1 else ""
        own_codes = {code for report in self.reports_of(ctx, self.audit_file) for code in report.subject_codes}
        if own_part and own_codes and own_codes != {own_part}:
            raise unable(f"套件计划和本文件报告所写零件号不一致，不能确定{source}的适用范围。")
        if not own_part and len(own_codes) == 1:
            own_part = next(iter(own_codes))

        # A number must be the complete value of a dedicated part field. Only a column headed as a combined
        # name and code ("产品名称/零件号 Name / Code") holds a name beside the part; there the row's part is
        # its single whole ID atom, and a cell with more than one ID stays unresolved.
        combined = self.list_part_heading(ctx, lists[0])
        row_parts = []
        for _, raw, _, _, _ in found:
            if _c(raw) in _PLACEHOLDERS | _DECLARED_NA:
                row_parts.append("")
            elif combined and not labelled_number(raw) and len(ids := parts_in(raw)) == 1:
                row_parts.append(next(iter(ids)))
            else:
                row_parts.append(raw.strip())
        written = {part for part in row_parts if part}
        items = [(where, feature, value, gauge) for where, _p, feature, value, gauge in found]
        if len(written) > 1:
            if not own_part:
                raise unable(f"{source}列有多个零件号，未能确定本零件号，不能选择适用特性行。")
            items = [item for item, part in zip(items, row_parts) if part == own_part]
            if not items:
                raise unable(f"{source}没有明确归属本零件号{own_part}的行，不能按空范围通过。")
            source += f"中明确归属本零件号{own_part}的行"
        elif written and own_part and written != {own_part}:
            raise unable(f"{source}所列零件号与本零件号{own_part}不符，不能确认适用的特性范围。")
        part = own_part or next(iter(written), "")
        status, reason = self.landed(source, items, *self.coverage(ctx, items, [part] * len(items), main))
        if status == "UNABLE":
            raise unable(reason)
        return status, reason

    def sheet_report(self, ctx: RuleContext, item: Any, ws: Any) -> Report | None:
        grid = self.grid(ctx, ws)
        if not grid:
            return None
        words = [_c(text) for text in grid.values()]
        title = f"{ws.title} " + " ".join(text for (r, _c2), text in sorted(grid.items()) if r <= 4)
        has = lambda *terms: any(term in word for word in words for term in terms)  # noqa: E731
        if any(word.startswith("cgk=") or word == "cgk" for word in words):
            kind = "Cgk"
        elif ("kappa" in _c(ws.title) or "kappa" in words) and (not self.plan_headers(grid) or any(compact(_text(value).partition(":")[0]) in _RESULT for value in grid.values())):
            kind = "Kappa"
        elif has("计数型") and any(_CONCLUSION_LABEL.match(word) for word in words):
            kind = "Attr"
        elif has("重复性和再现性", "重复性与再现性", "重复性及再现性", "repeatability", "r&r", "grr") and any(_CONCLUSION_LABEL.match(word) for word in words):
            kind = "GRR"
        else:
            return None
        report = Report(kind, item, f"“{ws.title}”", title=title)
        text = " ".join(grid.values())
        report.text = _c(text)
        report.parts = set(_PART.findall(unicodedata.normalize("NFKC", text).upper()))
        report.names = [value for value in self.glabel(grid, (*resources.GAUGE_NAME, "名称 Object", "测量工具名称")) if _c(value) not in _PLACEHOLDERS]
        report.numbers = [value for value in self.glabel(grid, (*resources.GAUGE_NUMBER, "编号")) if _c(value) not in _PLACEHOLDERS]
        # A dimension unit belongs to a declared measurement field or to an
        # explicit measurement-unit field, never to the gauge range or the plan.
        dimension_labels = {compact(label): field for field, aliases in (("parameter", _PARAMETER), ("limit", _LIMIT), ("unit", _UNIT_LABEL)) for label in aliases}
        data: dict[str, list[tuple[int, int, str]]] = {"parameter": [], "limit": [], "unit": []}
        unit_places = []
        for (row, col), text in grid.items():
            heading, _, inline = _text(text).partition(":")
            unit = re.fullmatch(r"(.+?)\s*\(([^()]+)\)", heading)
            field = dimension_labels.get(compact(unit[1] if unit else heading))
            if not field:
                continue
            if unit and field != "unit":
                unit_places.append((row, col, unit[2]))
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
        unit_places.extend(cell for cell in data["unit"] if cell[0] in scope)
        characteristic = [value for _, _, value in parameter_cells]
        units = {linear_unit(text) or "unresolved" for _, _, text in unit_places if _c(text) not in _PLACEHOLDERS}
        report.dimension_units = frozenset(units)
        report.study_cells = tuple(dict.fromkeys((ws, r, c) for r, c, _ in (*parameter_cells, *limit_cells, *unit_places)))
        report.studied = tuple(v for v in characteristic if _c(v) not in _PLACEHOLDERS)
        limits = [value for _, _, value in limit_cells]
        report.limits = tuple(v for v in limits if _c(v) not in _PLACEHOLDERS)
        characteristic += limits
        subjects = self.glabel(grid, ("零件号", "零件名称", "零件编号", "Part No.", "Part Number", "Part Name", "Product number", "测量对象: Measurement object"))
        report.subject_codes = frozenset(v.strip() for v in subjects if re.fullmatch(r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*", v.strip()) and any(ch.isdigit() for ch in v))
        report.characteristic = " ".join(value for value in characteristic if _c(value) not in _PLACEHOLDERS)
        people = self.glabel(grid, ("测量人员", "评价人员", "Analysing staff", "Measure staff", "测量日期", "分析日期", "Analysing date", "Measuring date", "日期", "Date"))
        report.signature = (kind, tuple(_c(p) for p in people), tuple(report.studied))
        # A different file name or gauge number alone does not prove a distinct study.
        report.place = Place.of(report.where, ws, 1, 1) if self.mine(item) else None

        def original(row: int, column: int) -> str:
            raw = ws.cell(row, column).value
            return raw if isinstance(raw, str) and not raw.startswith("=") else grid.get((row, column), "")

        for (row, column), cell in sorted(grid.items()):
            word = _c(cell)
            fields = re.split("[:：]", original(row, column), maxsplit=1)
            label, inline = fields[0], fields[1].strip() if len(fields) > 1 else ""
            if kind == "GRR":
                if compact(label) in _RESULT:
                    # Read the actual result field, not a rubric or an unselected
                    # checkbox further along the same row.
                    merged = ctx.ops.get_detailed_merge_info(ws, row, column)
                    next_col = (merged.max_col if merged else column) + 1
                    result = inline or original(row, next_col)
                    if result and not result.startswith("□"):
                        report.conclusions.append(result)
                        report.result_cells += ((ws, row, column if inline else next_col),)
                elif word in {"%grr", "%r&r", "ndc"} and (value := grid.get((row, column + 1))):
                    if re.fullmatch(r"-?\d+(?:\.\d+)?%?", _c(value)):
                        number = Decimal(_c(value).rstrip("%"))
                        if word == "ndc":
                            report.ndc = number
                        else:
                            if "%" in ws.cell(row, column + 1).number_format and not value.endswith("%"):
                                number *= 100
                            report.grr = number
                        report.result_cells += ((ws, row, column + 1),)
                elif re.match(r"^%(grr|r&r)=", word) and report.grr is None:
                    report.grr = self.formula_value(grid, row, column, ws=ws)
                elif re.match(r"^ndc=", word) and report.ndc is None:
                    report.ndc = self.formula_value(grid, row, column)
            elif kind in ("Kappa", "Attr"):
                if compact(label) in _RESULT:
                    values = [(column, inline)] if inline else self.right(grid, row, column, gap=0)
                    for c, value in values:
                        if value.endswith((":", "：")) or compact(value) in _RESULT:
                            break
                        report.conclusions.append(inline or original(row, c))
                        report.result_cells += ((ws, row, c),)
                elif word == "kappa" or ("kappa" in word and any(term in word for term in ("总体", "整体", "overall"))):
                    for c, value in self.right(grid, row, column):
                        if re.fullmatch(r"-?\d+(?:\.\d+)?", _c(value)):
                            (report.kappas if word == "kappa" else report.overall).append(Decimal(_c(value)))
                            report.result_cells += ((ws, row, c),)
            if kind == "GRR":
                role = _SUPPORT.get(compact(label))
                if role:
                    merged = ctx.ops.get_detailed_merge_info(ws, row, column)
                    c = column if inline.strip() else (merged.max_col if merged else column) + 1
                    value = inline.strip() or original(row, c)
                    report.supports.setdefault(role, []).append(value)
                    report.result_cells += ((ws, row, c if value else column),)
        return report

    @staticmethod
    def formula_value(grid: dict, row: int, column: int, ws: Any = None) -> Decimal | None:
        """The computed value under a formula label: the first number written after an "=" cell in the next rows."""
        for r in range(row + 1, row + 4):
            for c in range(max(1, column - 3), column + 6):
                if _c(grid.get((r, c), "")) == "=" and (value := grid.get((r, c + 1))) is not None and re.fullmatch(r"-?\d+(\.\d+)?%?", _c(value)):
                    number = Decimal(_c(value).rstrip("%"))
                    # A spreadsheet percentage cell stores a fraction (0.0415 = 4.15%).
                    if ws is not None and not _c(value).endswith("%") and "%" in ws.cell(r, c + 1).number_format:
                        number *= 100
                    return number
        return None

    def pdf_reports(self, item: Any) -> list[Report]:
        import fitz

        found: list[Report] = []
        records: dict[str, Report] = {}
        scanned = set(self.scanned(item))
        with fitz.open(str(item.file_url)) as document:
            pages = [
                (
                    page.number + 1,
                    [
                        (line["bbox"], raw)
                        for block in page.get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)["blocks"]
                        for line in block.get("lines", [])
                        if (raw := "".join(span["text"] for span in line["spans"]).strip())
                    ],
                )
                for page in document
                if page.number + 1 not in scanned
            ]
        for number, regions in pages:
            lines = [raw for _box, raw in regions]
            if not lines:
                continue
            text = " ".join(lines)
            head = " ".join(lines[:3])

            def after(label: str, offset: int = 1) -> str:
                index = next((i for i, line in enumerate(lines) if _c(line).rstrip(":") == _c(label)), None)
                return lines[index + offset] if index is not None and index + offset < len(lines) else ""

            def row_values(box):
                # Production PDFs can encode the label and its value as separate text runs.
                y = (box[1] + box[3]) / 2
                return sorted(((other, raw) for other, raw in regions if other[0] >= box[2] - 1 and abs((other[1] + other[3]) / 2 - y) <= 0.35 * (box[3] - box[1])), key=lambda entry: entry[0][0])

            def cite_value(report, box, label, raw):
                version = str((getattr(item, "file_metadata", {}) or {}).get("file_version_id") or getattr(item, "audit_id", ""))
                locator = {"kind": "pdf_region", "page": number, "bbox": list(box), "file_version_id": version, "fact": label}
                report.pdf_evidence.append(EvidenceSource(kind="structure", locator=json.dumps(locator, ensure_ascii=False), excerpt=raw[:500]))

            if any("重复性及再现性分析报告" in _c(line) or "gr&r报告" == _c(line) for line in lines):
                report = Report("GRR", item, f"第{number}页", title=head, text=_c(text))
                report.parts = set(_PART.findall(text.upper()))
                for box, raw in regions:
                    label, _sep, inline = re.split(r"([:：=])", raw, maxsplit=1) if re.search(r"[:：=]", raw) else (raw, "", "")
                    role = compact(label)
                    if role not in _RESULT | _SUPPORT.keys() | {"零件代号", "零件号", "量具名称", "量具编号", "特性", "测量参数", "%r&r", "%grr", "ndc"}:
                        continue
                    adjacent = row_values(box)
                    value = inline.strip()
                    where = box
                    if not value and adjacent:
                        where, value = adjacent[0]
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
                    elif role == "ndc" and re.fullmatch(r"\d+(?:\.\d+)?", _c(value)):
                        report.ndc = Decimal(_c(value))
                    elif role in {"%grr", "%r&r"} and re.fullmatch(r"\d+(?:\.\d+)?%", _c(value)):
                        report.grr = Decimal(_c(value).rstrip("%"))
                    else:
                        continue
                    if value:
                        cite_value(report, where, label, raw if inline.strip() else value)
                report.signature = ("GRR", tuple(report.numbers), _c(report.characteristic), number)
                found.append(report)
            elif "Attribute Report" in head:
                record = re.search(r"Record No:\s*(\S+)", text)
                key = record.group(1) if record else str(number)
                existing = records.get(key)
                if existing is None:
                    report = Report("Attr", item, f"第{number}页起（Record No {key}）", title=head)
                    report.parts = set(_PART.findall(text.upper()))
                    report.names = [after("Gage Name", 3)] if after("Gage Name", 3) else []
                    gauge_number = after("Gage Number", 3)
                    report.numbers = [gauge_number] if _c(gauge_number) not in _PLACEHOLDERS else []
                    report.characteristic = after("Denote Requirement", 5)
                    report.studied = (report.characteristic,) if report.characteristic else ()
                    report.signature = ("Attr", key)
                    records[key] = report
                    found.append(report)
                else:
                    report = existing
                report.text += _c(text)
                for box, line in regions:
                    word = _c(line)
                    if word in {"kappa", "overallkappa"}:
                        for where, raw in row_values(box):
                            if re.fullmatch(r"-?\d+(?:\.\d+)?", _c(raw)):
                                (report.kappas if word == "kappa" else report.overall).append(Decimal(_c(raw)))
                                cite_value(report, where, line, raw)
                    elif match := re.fullmatch(r"conclude(?:[:：]\s*(.+)|(Good|Marginal|Acceptable|Unacceptable|Poor|OK|NG|Pass|Fail))?", line, re.I):
                        # A PDF can concatenate the heading with the first rating. Never consume unlabelled words elsewhere on the page.
                        for where, raw in ([(box, match[1] or match[2])] if match[1] or match[2] else []) + row_values(box):
                            report.conclusions.append(raw)
                            cite_value(report, where, line, raw)
                if report.kappas or report.overall:
                    report.kind = "Kappa"
        return found

    def check_report(self, report: Report, facts: dict | None = None) -> tuple[str, str] | None:
        """A report's own failure (NG), or an UNABLE reason, or None when its conclusion and indices pass."""
        facts = facts or {}
        verdicts = [literal_rating(value) or facts.get(("conclusion", value), "unknown") for value in report.conclusions]
        if report.kind == "Cgk":
            return None
        opens: list[str] = []
        if not report.conclusions:
            opens.append("未读到结论")
        if "marginal" in verdicts:
            return "NG", f"{report.label}结论为有条件接受/临界类“{'；'.join(report.conclusions)}”，须整改后复评，按不通过处理"
        if "reject" in verdicts:
            return "NG", f"{report.label}结论“{'；'.join(report.conclusions)}”不是可接受"
        if "unknown" in verdicts:
            odd = [value for value, v in zip(report.conclusions, verdicts) if v == "unknown"]
            opens.append(f"结论“{'；'.join(odd)}”不能确定是否为可接受的写法")
        if report.kind == "GRR":
            if report.grr is None:
                opens.append("未能读出%GRR，底层指标是否达标尚未核实")
            elif report.grr > 30:
                return "NG", f"{report.label}%GRR为{report.grr.normalize()}%，大于30%，即使结论写可接受也按数据失真判不通过"
            elif report.grr > 10:
                answer = support(report, facts, "approval", "correction")
                if answer != "documented":
                    if answer == "unknown":
                        opens.append(f"%GRR为{report.grr}%，未能核实本次研究的客户批准或整改说明")
                    else:
                        return "NG", f"{report.label}%GRR为{report.grr}%（10%～30%），未附客户批准或整改说明"
            if report.ndc is None:
                opens.append("未能读出ndc，底层指标是否达标尚未核实")
            elif report.ndc < 5:
                answer = support(report, facts, "waiver")
                if answer != "documented":
                    if answer == "unknown":
                        opens.append(f"ndc为{report.ndc}，未能核实本次研究的公差带豁免说明")
                    else:
                        return "NG", f"{report.label}ndc为{report.ndc}，小于5且无公差带豁免说明"
        if report.kind == "Kappa":
            values = report.overall or report.kappas
            if not values:
                return "UNABLE", f"{report.label}未能读出Kappa值，底层指标是否达标尚未核实"
            if low := [value for value in values if value < Decimal("0.75")]:
                return "NG", f"{report.label}Kappa为{'、'.join(str(v) for v in low)}，低于0.75，即使结论写可接受也按数据失真判不通过"
        return ("UNABLE", report.label + "；".join(opens)) if opens else None

    @staticmethod
    def plan_feature_match(feature: str, report: Report) -> bool | None:
        """The report must study the plan characteristic, not just mention a gauge or a number."""
        if not report.studied:
            return False if not report.limits else None
        observed = {_c(v) for v in report.studied}
        if len(observed) != 1:
            return None
        written = next(iter(observed))
        expected = _c(feature)
        if not expected or expected in _DECLARED_NA | _PLACEHOLDERS:
            return None
        # A named characteristic can be matched literally. An isolated number,
        # range or nominal/tolerance must establish the full physical interval.
        numeric = expected.replace("−", "-")
        if any(pattern.fullmatch(numeric) for pattern in (_RANGE, _COMBINED, _SINGLE)):
            wanted = length_bounds(expected, (), frozenset())
            seen = length_bounds(written, report.limits, getattr(report, "dimension_units", frozenset()))
            return wanted == seen if wanted is not None and seen is not None else None
        if written == expected:
            return True
        return UaesMsa.characteristic_match(feature, feature, report, unique_name=True, unique_requirement=True)

    @rule("计划量具与GRR/Kappa报告匹配及报告结论与指标")
    def rule_2(self, ctx: RuleContext):
        plan, main, scanned = self.suite_plan(ctx)
        underlying = self.reports_of(ctx, self.audit_file)
        own = [report for report in underlying if report.kind != "Cgk"]
        facts = read_statements(own)
        failures, opens, notes, passed = [], [], [], []
        for report in own:
            for cell in (*report.study_cells, *(report.result_cells if isinstance(report, Report) else ())):
                self.cite(*cell)
            if isinstance(report, Report):
                self.__dict__.setdefault("_cited", []).extend(report.pdf_evidence)
            result = self.check_report(report, facts)
            if report.kind in ("GRR", "Kappa"):
                ctx.record_execution()
            if result is None:
                passed.append(self.checked(report))
            elif result[0] == "NG":
                failures.append(result[1])
            else:
                opens.append(result[1])
        if without := [report for report in own if report.kind == "Kappa" and not report.overall and len(report.kappas) > 1]:
            notes.append(f"{without[0].label}{'等' + str(len(without)) + '份Kappa研究' if len(without) > 1 else ''}没有总体Kappa，已逐项核对读到的各个Kappa值（含单个评价者的分项值）")
        suite_level = self.mine(main)
        reports = self.all_reports(ctx)
        elsewhere: list[str] = []  # Defects of other files' gauges: not in this file's scope.
        # A suite without any plan table fails in every one of its files (product owner, 2026-11-24).
        if not plan:
            if scanned:
                opens.append(f"同批次《{'》《'.join(scanned)}》有没有文字层的页面，尚不能确认是否有测量系统分析计划表")
            else:
                failures.append("文件内及同批次文件中没有测量系统分析计划表")
        if suite_level:
            if not any(report.kind in ("GRR", "Kappa") for report in reports):
                if any(self.scanned(item) for item in self.suite()):
                    opens.append("套件包含扫描页，不能仅根据文本提取断定缺少GR&R或Kappa报告")
                else:
                    failures.append("文件内及同批次文件中没有重复性及再现性（GR&R）报告或Kappa报告")
        groups: dict[tuple[str, str, str], list[PlanRow]] = {}
        for row in plan:
            gauge = row.gauge
            where = f"《{original_name(row.item)}》“{row.sheet}”第{row.row}行"
            key = gauge_family(gauge) or _c(gauge)
            if not _c(gauge) or _c(gauge) in _PLACEHOLDERS:
                if suite_level:
                    opens.append(f"{where}量具名称{'为空' if not _c(gauge) else '为占位词“' + gauge + '”'}，该项未审")
                continue
            if gauge_kind(gauge) == "mixed":
                if self.mine(self.gauge_file(ctx, key, "", main)):
                    opens.append(f"{where}量具名称“{gauge}”跨计数型与计量型，无法判定属哪一类，移交工程裁定")
                continue
            groups.setdefault((key, row.values.get("零件号", ""), row.values.get("特性名称", "")), []).append(row)
        # A passing sibling never authenticates this file's own study.
        for report in own:
            plan_matches = [(part, feature) for (_key, part, feature), rows in groups.items() if report.named(rows[0].gauge)]
            if not plan_matches or report.kind not in ("GRR", "Kappa"):
                continue
            same_part = [feature for part, feature in plan_matches if report.subject_codes == {part}]
            if not same_part:
                if len(report.subject_codes) == 1 and all(part and _c(part) not in _PLACEHOLDERS | _DECLARED_NA for part, _ in plan_matches):
                    failures.append(f"{report.label}所写零件号{'、'.join(report.subject_codes)}与计划中该量具的零件号不符")
                else:
                    opens.append(f"{report.label}未能唯一核实对应计划行的零件号")
            else:
                checks = [self.plan_feature_match(feature, report) for feature in same_part]
                if True not in checks:
                    if None in checks:
                        opens.append(f"{report.label}所判特性未能与同零件、同量具的计划行明确对应")
                    else:
                        failures.append(f"{report.label}未写出与同零件、同量具计划行匹配的特性")
        matched_here: list[str] = []
        for (key, part, feature), rows in groups.items():
            gauge = rows[0].gauge
            counting = gauge_kind(gauge) == "counting"
            wanted = "Kappa" if counting else "GRR"
            candidates = [r for r in reports if r.kind == wanted and r.named(gauge)]
            readings = [(r, self.plan_feature_match(feature, r)) for r in candidates if r.subject_codes == {part}]
            matched = [r for r, ok in readings if ok is True]
            unknown = (
                not part
                or _c(part) in _DECLARED_NA | _PLACEHOLDERS
                or not feature
                or _c(feature) in _PLACEHOLDERS
                or bool(scanned)
                or any(not r.subject_codes or (part in r.subject_codes and len(r.subject_codes) > 1) for r in candidates)
                or any(ok is None for _, ok in readings)
            )
            ctx.record_execution()  # Match the specific part, gauge and characteristic before counting reports.
            distinct = {r.signature for r in matched}
            where = "、".join(f"第{row.row}行" for row in rows)
            label = "以评价者为对象的Kappa研究" if counting else "GR&R报告"
            owner = self.gauge_file(ctx, key, wanted, main)
            defect = ""
            if not matched and unknown:
                if self.mine(owner):
                    opens.append(f"计划表{where}“{gauge}”未能核实同一零件号及所判特性“{feature}”的报告")
                continue
            if not matched:
                near = [r for r in reports if r.named(gauge)]
                why = ""
                if near:
                    kinds = {"GRR": "GR&R报告", "Kappa": "Kappa研究", "Attr": "计数型分析（无Kappa值）", "Cgk": "Cg/Cgk报告"}
                    described = []
                    for r in near[:3]:
                        said = "“" + r.characteristic + "”" if _c(r.characteristic) else "未写"
                        described.append(f"{r.label}为{kinds[r.kind]}，零件号{'、'.join(sorted(r.subject_codes)) or '未写'}，所判特性{said}")
                    why = "（同名报告：" + "；".join(described) + "）"
                defect = f"计划表{where}“{gauge}”（零件号{rows[0].values.get('零件号') or '未写'}）没有零件号与量具名称匹配、且写明所判特性的{label}{why}"
            else:
                ids = {row.values.get("量具编号", "") for row in rows}
                inconsistent_plans = len({(r.sheet, r.values.get("序号")) for r in rows}) < len(rows) and len({original_name(r.item) for r in rows}) > 1
                if len(rows) > 1 and (inconsistent_plans or any(not v or _c(v) in _PLACEHOLDERS | _DECLARED_NA for v in ids) or (len(distinct) < len(ids) and len(matched) >= len(ids))):
                    if self.mine(owner):
                        opens.append(f"计划表{where}“{gauge}”的台数或独立研究份数未能确认")
                    continue
                if len(distinct) < len(ids):
                    if unknown and self.mine(owner):
                        opens.append(f"计划表{where}“{gauge}”的报告份数未能核实")
                        continue
                    defect = f"同类量具报告份数不足：计划表列出{len(ids)}台“{gauge}”（{where}），匹配的{label}只有{len(distinct)}份"
            if self.mine(owner):
                if defect:
                    failures.append(defect)
                else:
                    matched_here.append(f"计划表{where}“{gauge}”有{len(distinct)}份零件号、量具名称匹配且写明所判特性的{label}（{'、'.join(dict.fromkeys(r.label for r in matched))}）")
            elif defect:
                elsewhere.append(f"“{gauge}”的缺陷归《{original_name(owner)}》")
        if elsewhere:
            notes.append("计划表中" + "；".join(elsewhere) + "，不在本文件归属范围内")
        tail = ("；提示：" + "；".join(notes[:4])) if notes else ""
        if failures:
            return "NG", "；".join(failures[:5]) + ("等" if len(failures) > 5 else "") + "。" + tail
        if opens:
            raise unable("；".join(opens[:4]) + "，需人工复核。" + tail)
        done = []
        if passed:
            done.append("本文件报告" + "；".join(passed))
        done.extend(matched_here)
        if not done:
            if elsewhere or (underlying and all(report.kind == "Cgk" for report in underlying)):
                ctx.record_execution()  # The original or a scoped comparison establishes the local boundary.
                done.append("本文件没有GR&R或Kappa报告，已核对没有归本文件的量具缺陷")
            else:
                raise unable("尚不能核实本文件对应的报告或量具，不按空结果通过。" + tail)
        return "PASS", "；".join(done) + "。" + tail
