"""UAES U01 clause checks."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from documents.excel.pictures import xls_pictures, xlsx_pictures
from documents.files.printed import printed_table, printed_text
from documents.files.text_rows import scanned_pages
from documents.original import Original
from documents.pdf import PdfSpec
from documents.table.address import ref

from audit.checker_lib.uaes.diagnostic_sites import checked_text_range, native_pdf_locator
from audit.checker_lib.uaes.resources.inspection import CUSTOMER_MARKERS, OK_VALUES, REJECT_VALUES, SIGNATURE_MARKERS
from audit.checker_lib.uaes.tables import HOLLOW, PLACEHOLDERS, TableFacts, cell_text, filled_cells, open_tables, required_section, sheet_extent
from audit.checker_lib.uaes.visual import picture_png
from audit.contracts import EvidenceSource, GroupContextInput
from audit.engine.checkers.dimension_measurement_policy import comparable_unit, comparison_range, in_unit, normalize_comparisons, quantity_unit, unit_key
from audit.engine.rule_engine import Row, Sheet, Table
from audit.engine.rule_engine.context import ResolvedColumn, unable
from audit.engine.rule_engine.contracts import RuleResource
from audit.models import ExcelRange, ModelObservation
from audit.proofs import NumericInterval
from audit.tools.audit_ir import Read
from audit.tools.batch import version_of
from audit.tools.compare import compact
from audit.tools.read import evidence_source
from audit.tools.row_fields import split_unit_header
from audit.tools.visual import transcribe, visual_frame

_NUMBER = r"[-+]?\d+(?:\.\d+)?"
_LOWER = r"(?:下限(?:值)?|最小(?:值)?|不小于|不低于|大于等于|至少|min(?:imum)?\.?|LSL)"
_UPPER = r"(?:上限(?:值)?|最大(?:值)?|不大于|不高于|小于等于|至多|max(?:imum)?\.?|USL)"


def unfilled(value: Any) -> bool:
    """A cell holding only “/”: nothing was filled in, not a reading (IR:1)."""
    return isinstance(value, str) and unicodedata.normalize("NFKC", value).strip() == "/"


_DATUM = r"[丨|]?\s*[A-Z](?:[\s\-丨|]*[A-Z])*"
_ZONE = re.compile(rf"(?P<symbol>//|[◎⊥○⌖∥⌒⌓↗⏥⌯▱])?\s*(?P<diameter>[ΦφØø⌀]?)\s*(?P<limit>{_NUMBER})\s*(?P<datum>{_DATUM})?")
_ROUGHNESS = re.compile(rf"(?i:R[az]\s*max)\s*({_NUMBER})\s*(?:{_DATUM})?")


def numeric_text(value: Any) -> str:
    text = unicodedata.normalize("NFKC", "" if value is None else str(value))
    return normalize_comparisons(text)


def geometric_value(value: str, *, datum: bool):
    """Keep control type, zone shape and ordered datum references separate from the tolerance value."""
    text = numeric_text(value).strip().replace("丨", "|")
    if datum:
        text = text.strip("|").strip()
        return re.sub(r"\s*\|\s*|\s+", "|", text) if re.fullmatch(_DATUM, text) else None
    zone = _ZONE.fullmatch(text)
    if zone and not zone["datum"]:
        return (zone["symbol"] or "").replace("//", "∥"), bool(zone["diameter"]), Decimal(zone["limit"])
    return None


def _closed(lower: Decimal, upper: Decimal, unit: str) -> NumericInterval | None:
    return NumericInterval(unit=unit, lower=lower, upper=upper) if lower <= upper else None


# A property symbol may contain digits (Rp0.2). Only the comparison carries the limit.
_PROPERTY = re.compile(r"^(?:[A-Z][a-z]?|[一-龥]+(?:[力度率]|\s*\([A-Za-z]+\d*(?:\.\d+)?\)))\s*(?=[<≤>≥])")


def _field_unit(written: str, heading: str) -> str | None:
    """A heading and an inline unit on the same field must agree in scale."""
    unit, error = comparable_unit(written, heading, set())
    if error or (heading and in_unit(Decimal(1), heading, unit) != 1):
        return None
    return unit


@dataclass(frozen=True)
class Nominal:
    """A value without stated tolerance cannot establish an out-of-range measurement."""

    value: Decimal
    unit: str


@dataclass(frozen=True)
class GeometricField:
    role: str
    header: EvidenceSource
    value: EvidenceSource
    blank: bool


def _named_limit(text: str) -> str:
    """Only complete, explicit bound labels supply an otherwise missing comparison sign."""
    for name, sign in ((_LOWER, "≥"), (_UPPER, "≤")):
        if label := re.fullmatch(rf"{name}\s*[:=]?\s*(.*)", text, re.I):
            rest = label[1]
            if rest.startswith((">", "≥", "<", "≤")):
                return rest if (rest[0] in ">≥") == (sign == "≥") else text
            return sign + rest
        if label := re.fullmatch(rf"({_NUMBER}(?:\s*[a-zA-Zμµ°%]+)?)\s*{name}", text, re.I):
            return sign + label[1]
    return re.sub(r"^(大于|小于)\s*(?=[-+\d])", lambda match: ">" if match[1] == "大于" else "<", text)


def limits(requirement: Any, heading: str = "", *, dimension: bool = True) -> NumericInterval | Nominal | None:
    """Read the whole requirement in its written unit, without borrowing an adjacent standard."""
    if type(requirement) not in (int, float, str):
        return None
    text = numeric_text(requirement).strip()
    # A trailing chamfer angle is not the unit of the length tolerance.
    text = re.sub(r"\s*\*\s*\d+(?:\.\d+)?\s*°\s*$", "", text).strip()
    # In a test duration a trailing "min" can denote minutes, not a lower bound.
    minutes = not dimension and re.fullmatch(rf"{_NUMBER}\s*min\.?", text, re.I)
    body, written = quantity_unit(text if minutes else _named_limit(text))
    # A single capital letter after a geometric tolerance may identify a datum.
    if written and written not in {"mm", "μm", "um", "毫米", "微米"} and (_ZONE.fullmatch(text) or _ROUGHNESS.fullmatch(text)):
        body, written = text, ""
    unit = _field_unit(written, heading)
    if unit is None:
        return None
    if re.search("[<≤>≥]", body):
        expr = re.sub(r"^(?:要求|requirement)\s*:?\s*", "", body, flags=re.I)
        if unit:
            expr = _PROPERTY.sub("", expr)
        return comparison_range(expr, unit or "原值")
    match = re.fullmatch(rf"(?:[A-Z][a-z]?|其他)?\s*\(\s*({_NUMBER})\s*[-~～]\s*({_NUMBER})\s*\)", body)
    if match:
        low, high = map(Decimal, match.groups())
        return _closed(low, high, unit or "原值")
    unit = unit or "原值"
    match = _ZONE.fullmatch(body)
    if match and (match["symbol"] or match["datum"]):
        return _closed(Decimal(0), Decimal(match["limit"]), unit)
    match = _ROUGHNESS.fullmatch(body)
    if match:
        return _closed(Decimal(0), Decimal(match.group(1)), unit)
    if nominal_value := re.fullmatch(rf"[ΦφØø⌀R]?\s*({_NUMBER})", body):
        return Nominal(Decimal(nominal_value[1]), unit)
    body = re.sub(r"^\*?\s*(?:\d+\s*[*xX×]\s*)?[ΦφØøR]?\s*", "", body)
    match = re.fullmatch(rf"({_NUMBER})\s*±\s*({_NUMBER})", body)
    if match:
        nominal, tolerance = Decimal(match.group(1)), abs(Decimal(match.group(2)))
        return _closed(nominal - tolerance, nominal + tolerance, unit)
    match = re.fullmatch(rf"({_NUMBER})\s*\(\s*({_NUMBER})\s*/\s*({_NUMBER})\s*\)", body)
    if match:
        nominal, upper, lower = map(Decimal, match.groups())
        return _closed(nominal + lower, nominal + upper, unit)
    match = re.fullmatch(rf"(\d+(?:\.\d+)?)\s*({_NUMBER})\s*/\s*({_NUMBER})", body)
    if match:
        nominal, first, second = (Decimal(item) for item in match.groups())
        return _closed(nominal + min(first, second), nominal + max(first, second), unit)
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*\+\s*(\d+(?:\.\d+)?)", body)
    if match:
        nominal, tolerance = Decimal(match.group(1)), Decimal(match.group(2))
        return _closed(nominal, nominal + tolerance, unit)
    return None


def reading(value: Any, number_format: str, unit: str, heading: str = "") -> NumericInterval | None:
    """An unqualified number uses the column's unit. Preserve the open end of a reported limit."""
    if isinstance(value, bool) or value is None:
        return None
    target = "" if unit == "原值" else unit
    if isinstance(value, (int, float)):
        actual_unit = "%" if "%" in number_format else ""
        number = Decimal(str(value)) * (100 if actual_unit else 1)
        sign = ""
    else:
        body, actual_unit = quantity_unit(numeric_text(value).strip())
        match = re.fullmatch(rf"(≤|<=|<|≥|>=|>)?\s*({_NUMBER})", body)
        if not match:
            return None
        sign, number = match[1] or "", Decimal(match[2])
    source_unit = _field_unit(actual_unit, heading)
    if source_unit is None or source_unit and (not target or comparable_unit(target, "", {source_unit})[1]):
        return None
    number = in_unit(number, source_unit, target)
    if sign in ("≤", "<=", "<"):
        return NumericInterval(unit=unit, upper=number, upper_inclusive=sign != "<")
    if sign:
        return NumericInterval(unit=unit, lower=number, lower_inclusive=sign != ">")
    return NumericInterval(unit=unit, lower=number, upper=number)


@dataclass
class Report:
    title: str
    sheet: Sheet
    rows: list[Row]
    band: range
    ok_column: int | None
    nok_column: int | None
    header: int
    evaluation_gap: str = ""
    requirement_unit: Read[str] | None = None
    sample_unit: Read[str] | None = None
    customer_band: range = range(0)
    customer_unit: Read[str] | None = None
    bounds: dict[str, tuple[int, int, str]] = field(default_factory=dict)
    offsets: bool = False
    shared: bool = False
    groups: dict[int, Row] = field(default_factory=dict)
    cavity_mark: str = ""
    cavity_source: EvidenceSource | None = None
    conflicting_cavity: bool = False
    sample_labels: dict[int, tuple[int, str]] = field(default_factory=dict)
    result_labels: int | None = None

    def cavity(self, row: Row) -> str:
        if self.conflicting_cavity:
            return ""
        if "尺寸报告穴号" in row.columns and compact(value := row.value("尺寸报告穴号")):
            cavity = _identifier(value)
            if self.cavity_mark and self.cavity_mark != cavity:
                return ""
            return cavity
        return self.cavity_mark

    def customer(self, row: int, column: int) -> bool:
        if self.shared:
            return row in self.groups and row == self.groups[row].row_index + 2 and column in self.band[-5:]
        return column in self.customer_band

    def requirement_cells(self, row: Row) -> tuple[tuple[int, int], ...]:
        """Bind a split specification to the actual label and value of each applicable bound."""
        anchor = self.groups.get(row.row_index, row)
        cells: list[tuple[int, int]] = []
        for name, (header, col, _) in self.bounds.items():
            if compact(anchor.value(name)) not in {"", "/"}:
                cells.extend(((anchor.row_index, col), (header, col)))
        if not cells or self.offsets:
            cells.insert(0, (anchor.row_index, anchor.columns[f"{self.title}要求"].header_col))
        return tuple(dict.fromkeys(cells))

    def requirement(self, row: Row) -> str:
        anchor = self.groups.get(row.row_index, row)
        value = anchor.value(f"{self.title}要求")
        nominal = "" if value is None else str(value).strip()
        parts = {}
        units = set()
        for name, (_, _, heading) in self.bounds.items():
            raw = anchor.value(name)
            if compact(raw) in {"", "/"}:
                continue
            body, written = quantity_unit(numeric_text(raw).strip())
            unit = _field_unit(written, heading)
            if unit is None:
                return f"{name} {raw}（单位不明）"
            if unit:
                units.add(unit)
            if self.offsets and re.fullmatch(_NUMBER, body) and not body.startswith(("+", "-")):
                body = "+" + body
            parts[name[-2:]] = body
        if not parts:
            return nominal
        labels = "、".join(f"{name}{text}" for name, text in parts.items())
        if len(units) > 1:
            return f"{labels}（限值单位不同）"
        unit = next(iter(units), "")
        if self.offsets:
            if not nominal or len(parts) != 2:
                return f"{nominal} {labels}（名义值或偏差不全）"
            return f"{nominal}({parts['上限']}/{parts['下限']}){unit}"
        return " 且 ".join(_named_limit(name + body) for name, body in parts.items()) + unit

    def measurement_unit(self, column: int) -> Read[str] | None:
        return self.customer_unit if column in self.customer_band else self.sample_unit

    def group_heading(self, position: int) -> bool:
        """A lone identifier spanning No. and Requirements before numbering restarts is a section heading."""
        row = self.rows[position]
        serial = row.columns.get(f"{self.title}序号")
        if serial is None or not position or position + 1 == len(self.rows):
            return False
        merged = self.sheet.ctx.ops.get_detailed_merge_info(self.sheet.ws, row.row_index, serial.header_col)
        if not merged or merged.min_row != merged.max_row or merged.min_col != serial.header_col or merged.max_col != row.columns[f"{self.title}要求"].header_col:
            return False
        following = self.rows[position + 1]
        return (
            self.item_number(following) == "1"
            and bool(compact(self.requirement(following)))
            and bool(re.fullmatch(r"(?=.*[a-z])(?=.*\d)[a-z0-9]+(?:-[a-z0-9]+)+", compact(self.item_number(row))))
            and len(filled_cells(self.sheet, row_min=row.row_index, row_max=row.row_index)) == 1
        )

    def standard(self, requirement: Any) -> NumericInterval | Nominal | None:
        return limits(requirement, self.requirement_unit.raw if self.requirement_unit else "", dimension=self.title == "尺寸报告")

    def item_number(self, row) -> str:
        row = self.groups.get(row.row_index, row)
        column = f"{self.title}序号"
        value = row.value(column) if column in row.columns else None
        return _identifier(value)


def _identifier(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return "" if value is None else str(value).strip()


class SignaturePicture(ModelObservation):
    handwritten_signature: bool | None
    ink_seal: bool | None
    issuer: str | None
    seal_type: Literal["company", "inspection", "other", "unclear"] | None


PICTURE_PROMPT = (
    "这是样品检验报告工作表签署区中嵌入的一张图片。请只描述图片本身，不判断是否合格。\n"
    "handwritten_signature：图片中有手写笔迹的签名为 true；只有印刷体文字、印章、标志或空白为 false；看不清为 null。\n"
    "ink_seal：图片中有公司印章（公章、专用章等的印迹或其图像，电子章图片也算）为 true；品牌标志、表头 logo、签名、文字为 false；看不清为 null。"
    "issuer照录章面的公司全称，seal_type区分仅有公司名称的公章(company)、质量检验专用章(inspection)、其他专用章(other)。无法辨识则填null；不得判断效力。"
)


@contextmanager
def read_inspection(doc: Original, batch: GroupContextInput, *, resource: RuleResource, layouts: tuple[PdfSpec, ...], reports: dict[str, str]) -> Iterator[InspectionReports]:
    with open_tables(doc, resource, layouts, tuple(reports)) as tables:
        yield InspectionReports(doc, batch, tables, reports)


@dataclass
class InspectionReports:
    """Read requirements, measurements, signatures and item-specific permits for one ISIR."""

    doc: Original
    batch: GroupContextInput
    tables: TableFacts
    report_titles: dict[str, str]
    sheet_pictures: dict = field(default_factory=dict)
    picture_facts: dict[bytes | None, SignaturePicture] = field(default_factory=dict)

    def geometric_columns(self, report: Report) -> Iterator[tuple[str, int, EvidenceSource]]:
        """Only explicit columns can assign the separate drawing operands."""
        last = report.rows[0].row_index - 1 if report.rows else report.header
        for cell in filled_cells(report.sheet, row_min=report.header, row_max=last):
            name = compact(cell_text(cell))
            if name in {"形位公差", "几何公差", "gd&t"}:
                field = "形位公差"
            elif name in {"基准", "datum"}:
                field = "基准"
            elif any(term in name for term in ("形位", "几何公差", "基准", "datum", "gd&t")):
                field = ""
            else:
                continue
            yield field, cell.col_index, self.tables.cite(report.sheet, cell.row_index, cell.col_index)

    def geometric_field(self, report: Report, row: int, role: str, column: int, header: EvidenceSource) -> GeometricField:
        source = self.tables.cite(report.sheet, row, column)
        blank = not source.excerpt.strip() and checked_text_range(self.tables, report.sheet, row, column, row, column) is not None
        return GeometricField(role, header, source, blank)

    def matching_sheets(self, terms: tuple[str, ...]):
        book = self.tables.scope.workbook
        if book is None:
            raise unable("原件未能读出表格，无法核实内部气泡图。")
        sheets = []
        words = {compact(word) for word in terms}
        for ws in book.worksheets:
            if any(word in compact(ws.title) for word in words):
                sheets.append(ws.title)
                continue
            sheet = Sheet(self.tables.scope, ws)
            captions = [cell for cell in filled_cells(sheet) if compact(cell_text(cell)) in words]
            if captions:
                sheets.append(ws.title)
                for cell in captions:
                    self.tables.cite(sheet, cell.row_index, cell.col_index)
        self.cite_sheet_names()
        return sheets

    def cite_sheet_names(self) -> tuple[EvidenceSource, ...]:
        sources = []
        if self.doc.path.suffix.lower() != ".pdf" and self.tables.scope.workbook is not None:
            for sheet in self.tables.scope.workbook.worksheets:
                source = evidence_source(self.doc.file_version_id, {"kind": "xlsx_range", "sheet": sheet.title, "start": "A1", "end": "A1", "fact": "worksheet_title"}, "")
                sources.append(source)
            self.tables.reads.include(sources)
        return tuple(sources)

    def report_inventory(self) -> tuple[EvidenceSource, ...]:
        """Titles alone witness this inventory only when every worksheet identifies exactly one report kind."""
        sources = self.cite_sheet_names()
        for source in sources:
            sheet_name = getattr(source.locator, "sheet", "") or source.excerpt
            if sum(name in compact(sheet_name) or english in compact(sheet_name) for name, english in self.report_titles.items()) != 1:
                return ()
        return sources

    def confirm_cover_identity(self, part: str) -> str:
        ctx = self.tables.scope
        for ws in ctx.workbook.worksheets:
            if "cover" not in compact(ws.title) and "封面" not in ws.title:
                continue
            for cell in filled_cells(Sheet(ctx, ws), row_max=40):
                match = re.fullmatch(r"\s*零件号\s*/\s*Subject Number\s*[:：]\s*(.+?)\s*", str(cell.value() or ""), re.I)
                if match and match[1].strip() and match[1].strip() != part:
                    return ""
        return part

    def readable(self, *, pictures: bool = False) -> None:
        """Stop at scanned pages. Tables read from the copy the vision model transcribed; `pictures` (signatures, seals) only from the original."""
        if unread := scanned_pages(str(self.doc.path) if pictures else self.tables.readable_path(self.doc)):
            raise unable(f"原件第{'、'.join(map(str, unread))}页的扫描内容未能核实，需人工复核。")

    def reports(self, title: str) -> list[Report]:
        ctx = self.tables.scope
        if ctx.workbook is None:
            return []
        found = []
        for sheet in Table(ctx).find_sheets(title):
            # The four forms share the same columns. Their headers alone cannot identify a report.
            kinds = {name for name, english in self.report_titles.items() if compact(name) in compact(sheet.title) or english in compact(sheet.title)}
            if any(term in compact(sheet.title) for term in ("尺寸检验报告", "尺寸检验表")):
                kinds.add("尺寸报告")
            if not kinds:
                for cell in filled_cells(sheet, row_max=10):
                    value = compact(cell_text(cell))
                    for name, english in self.report_titles.items():
                        if value in {compact(name), english, english + "report", name + english, english + name, name + english + "report", english + "report" + name} or (
                            name == "尺寸报告" and value in {"dimensioncheck/尺寸检查", "尺寸检验报告", "尺寸检验表"}
                        ):
                            kinds.add(name)
                            self.tables.cite(sheet, cell.row_index, cell.col_index)
            if kinds and title not in kinds:
                continue
            if kinds != {title}:
                raise unable(f"工作表“{sheet.title}”有检验报告通用表头，尚不能确认所属分部。")
            section = required_section(sheet, f"{title}区")
            supplier = section.column(f"{title}供应商实测值")
            header = supplier.data_start_row - 1
            if top := ctx.ops.get_detailed_merge_info(sheet.ws, header, supplier.header_col):
                header = top.min_row
            extra = ("尺寸报告下限", "尺寸报告上限", "尺寸报告穴号", "尺寸报告样件号") if title == "尺寸报告" else ()
            columns = section.columns(f"{title}供应商实测值", optional=(f"{title}序号", f"{title}客户实测值", f"{title}要求", *extra))
            evaluation = ctx.optional_column(section.resolved, f"{title}评价")
            merged = ctx.ops.get_detailed_merge_info(sheet.ws, header, evaluation.header_col) if evaluation else None
            ok_column = nok_column = None
            evaluation_gap = ""
            if merged and merged.max_col > merged.min_col:
                for column in range(merged.min_col, merged.max_col + 1):
                    label = compact(sheet.cell(merged.max_row + 1, column).value()).rstrip(".")
                    if label in OK_VALUES | {"合格"}:
                        ok_column = column
                    elif label in REJECT_VALUES | {"不合格"}:
                        nok_column = column
                if ok_column is None or nok_column is None:
                    evaluation_gap = f"“{sheet.title}”Evaluation下未能定位OK与NOT OK两栏"
            elif evaluation:
                ok_column = evaluation.header_col
            else:
                evaluation_gap = f"“{sheet.title}”未能定位结果栏"

            bounds = {}
            offsets = set()
            for name in ("尺寸报告下限", "尺寸报告上限"):
                if bound := columns.get(name):
                    line = bound.data_start_row - 1
                    raw = numeric_text(sheet.cell(line, bound.header_col).value()).strip()
                    label, unit = split_unit_header(raw)
                    if compact(label) in {"上差usl", "下差lsl"}:
                        offsets.add(name)
                    elif compact(label) not in {compact(alias) for alias in ctx.resource.columns[name].aliases}:
                        columns.pop(name)
                        continue
                    bounds[name] = (line, bound.header_col, unit_key(unit or ""))
            required = columns.get(f"{title}要求")
            required_unit = self.heading_unit(sheet, header, required) if required else None
            if required is None:
                if not bounds or offsets:
                    raise unable(f"“{sheet.title}”未能定位要求或限值")
                columns[f"{title}要求"] = columns[next(iter(bounds))]
            if offsets and len(offsets) != len(bounds):
                raise unable(f"“{sheet.title}”未能区分公差偏差和绝对限值")
            rows = list(section.rows_from(columns))
            report = Report(title, sheet, rows, supplier.band, ok_column, nok_column, header, evaluation_gap, required_unit, bounds=bounds, offsets=bool(offsets))
            if nok_column is not None and merged:
                report.result_labels = merged.max_row + 1
            customer = columns.get(f"{title}客户实测值")
            if customer and customer.header_col == supplier.header_col:
                report.shared = True
            else:
                report.sample_unit = self.heading_unit(sheet, header, supplier)
            if customer and not report.shared and self.customer_heading(sheet, header, customer):
                report.customer_band = customer.band
                report.customer_unit = self.heading_unit(sheet, header, customer) or Read("", self.tables.cite(sheet, header, customer.header_col))
            if title == "尺寸报告":
                self.dimension_layout(report)
            found.append(report)
        return found

    def dimension_layout(self, report: Report) -> None:
        sheet = report.sheet
        markings = set()
        for marker in re.finditer(r"第(\d+)穴|\((\d+)穴\)", numeric_text(sheet.title)):
            markings.add(marker[1] or marker[2])
        for cell in filled_cells(sheet, row_max=report.header):
            if match := re.fullmatch(r"(?:第(\d+)穴|(?:模?穴号|Cavity No\.?)\s*[:：]\s*([a-zA-Z0-9-]+))", cell_text(cell), re.I):
                markings.add(match[1] or match[2])
                report.cavity_source = self.tables.cite(sheet, cell.row_index, cell.col_index)
        if len(markings) == 1:
            report.cavity_mark = markings.pop()
        elif markings:
            report.conflicting_cavity = True
        for col in (*report.band, *report.customer_band):
            top = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, report.header, col)
            if not top or top.max_col == top.min_col:
                continue
            line = top.max_row + 1
            label = _identifier(sheet.cell(line, col).value())
            if (not report.rows or line < report.rows[0].row_index) and re.fullmatch(r"(?:(?:样件|样品|sample|#)\s*)?[a-z]*\d+", label, re.I):
                report.sample_labels[col] = (line, label)
        if not report.shared or len(report.band) != 10 or [label for _, label in report.sample_labels.values()] != [str(i) for i in range(1, 11)]:
            return
        if not self.shared_instructions(report):
            return
        # A 25+5 assignment needs three contiguous lines of the same item. Never carry
        # a requirement to a new number, cavity or conflicting specification.
        rows = {r.row_index: r for r in report.rows}
        for first in report.rows:
            if first.row_index in report.groups or not report.requirement(first) or first.row_index + 2 > sheet.ws.max_row:
                continue
            # The row iterator only selects rows with an item or a reading. The form's
            # empty continuation lines can still carry their own result marks.
            span = range(first.row_index, first.row_index + 3)
            if any(cell.col_index not in (report.ok_column, report.nok_column) for line in span if line not in rows for cell in filled_cells(sheet, row_min=line, row_max=line)):
                continue
            group = [rows[line] if line in rows else replace(first, row_index=line) for line in span]
            if all(report.item_number(r) in ("", report.item_number(first)) and report.requirement(r) in ("", report.requirement(first)) and report.cavity(r) == report.cavity(first) for r in group):
                report.groups.update((row.row_index, first) for row in group)
                rows.update((row.row_index, row) for row in group)
        report.rows = [rows[line] for line in sorted(rows)]

    def shared_instructions(self, report: Report) -> bool:
        """Check the original heading's instruction. A ten-column grid does not identify the parties."""
        sheet = report.sheet
        row, col = report.header, report.band.start
        self.tables.cite(sheet, row, col)
        note = getattr(sheet.ws.cell(row, col), "comment", None)
        if self.doc.path.suffix.lower() == ".xls":
            import xlrd

            original = xlrd.open_workbook(file_contents=self.doc.content, formatting_info=True).sheet_by_name(sheet.title)
            note = original.cell_note_map.get((row - 1, col - 1))
        if not note:
            return False
        text = compact(note.text)
        return not re.search("无需|不需|不用|不得|取消", text) and bool(re.search(r"供应商[^。]*?(?<!\d)25件[^。]*第三行[^。]*最后(?:五|5)个[^。]*客户[^。]*复测", text))

    @staticmethod
    def customer_heading(sheet: Sheet, header: int, column: ResolvedColumn) -> bool:
        """Only the actual-value heading and its own unit qualify, not remarks about a measurement."""
        label = numeric_text(sheet.cell(header, column.header_col).value()).strip()
        names = {compact(alias) for alias in sheet.ctx.resource.columns[column.column_name].aliases}
        name, _ = split_unit_header(label)
        if compact(label) in names or compact(name) in names:
            return True
        suffix = re.fullmatch(r"(.+?)([\s/:]+(?:单位\s*:\s*)?)([a-zA-Zμµ°%一-龥]+)", label)
        if not suffix or compact(suffix[1]) not in names:
            return False
        return "单位" in suffix[2] or "/" in suffix[2] or comparable_unit(unit_key(suffix[3]), "", set())[1] is None

    def heading_unit(self, sheet: Sheet, header: int, column: ResolvedColumn) -> Read[str] | None:
        label = numeric_text(sheet.cell(header, column.header_col).value()).strip()
        aliases = sheet.ctx.resource.columns[column.column_name].aliases
        if any(compact(label) == compact(alias) for alias in aliases):
            return None
        _, suffix = split_unit_header(label)
        if not suffix:
            # Only the suffix after the bound heading can supply a unit.
            for alias in aliases:
                if match := re.search(re.escape(alias.split("/")[-1]) + r"[\s/:]+\s*(.+)$", label):
                    suffix = match[1]
                    break
        if not suffix:
            return None
        unit = unit_key(re.sub(r"^单位\s*:\s*", "", suffix.strip()).strip())
        return Read(unit, self.tables.cite(sheet, header, column.header_col))

    def by_titles(self, titles: tuple[str, ...]) -> tuple[list[Report], list[str]]:
        ctx = self.tables.scope
        found, missing = [], []
        for title in titles:
            reports = self.reports(title)
            if not reports:
                missing.append(title)
            found.extend(reports)
        if missing:
            self.cite_sheet_names()
        if missing and (ctx.workbook is None or scanned_pages(self.tables.readable_path(self.doc))):
            raise unable(f"PDF原件未能读出表格，尚不能确认是否包含{'、'.join(missing)}，需人工复核。")
        if missing and self.tables.limitation:
            raise unable(f"未找到{'、'.join(missing)}，但原件表格未能完整读出（{self.tables.limitation.rstrip('。')}），尚不能确认是否缺少，需人工复核。")
        return found, missing

    @staticmethod
    def requirement_rows(report: Report) -> list:
        return [row for row in report.rows if compact(report.requirement(row))]

    def header_mark(self, report: Report, spellings: tuple[str, ...]) -> str | None:
        """IR:2's whole-table mark of a function or reliability report: its text, written in the header or first row."""
        rows = [report.header, report.header + 1, *(row.row_index for row in report.rows[:1])]
        marks = [compact(mark) for mark in spellings]
        for row in dict.fromkeys(rows):
            for cell in filled_cells(report.sheet, row_min=row, row_max=row):
                written = cell_text(cell)
                if compact(written) in marks and (
                    row == report.header or cell.col_index in {r.columns[f"{report.title}要求"].header_col for r in report.rows} or len(filled_cells(report.sheet, row_min=row, row_max=row)) == 1
                ):
                    self.tables.cite(report.sheet, row, cell.col_index)
                    return written
        return None

    @staticmethod
    def evaluation_marks(report: Report, row: int) -> tuple[str, str | None]:
        assert report.ok_column is not None
        selected = compact(report.sheet.cell(row, report.ok_column).value()).rstrip(".")
        rejected = None if report.nok_column is None else compact(report.sheet.cell(row, report.nok_column).value()).rstrip(".")
        return selected, rejected

    @staticmethod
    def measurement_cells(report: Report, row: int) -> Iterator[tuple[int, Any, str]]:
        """Cells with a reading. A “/” only says nothing was filled in (IR:1)."""
        for column in (*report.band, *report.customer_band):
            cell = report.sheet.cell(row, column)
            if cell.has_data() and not unfilled(cell.value()):
                yield column, cell.value(), cell.number_format()

    def signature_area(self, report: Report) -> tuple[int, int, int, int] | None:
        """(first row, first column, last row, last column) of a report's 供应商负责人 area: its label rows, from the
        label to the customer's sign-off on those rows."""
        rows, columns = sheet_extent(report.sheet)
        markers = [compact(marker) for marker in SIGNATURE_MARKERS]
        labels = [cell for cell in filled_cells(report.sheet, row_min=report.header) if any(marker in compact(cell_text(cell)) for marker in markers)]
        if not labels:
            return None
        first, last = min(cell.row_index for cell in labels), max(cell.row_index for cell in labels)
        left = min(cell.col_index for cell in labels)
        customers = [compact(marker) for marker in CUSTOMER_MARKERS]
        right = min(
            (
                cell.col_index
                for row in range(first, last + 1)
                for cell in filled_cells(report.sheet, row_min=row, row_max=row)
                if cell.col_index > left and any(marker in compact(cell_text(cell)) for marker in customers)
            ),
            default=columns + 1,
        )
        # Follow the actual merged field when available. Otherwise extend the side-by-side
        # signature block up to the next printed row, not into a neighbouring section.
        merged = self.tables.scope.ops.get_detailed_merge_info(report.sheet.ws, first, left)
        if merged is not None:
            last = max(last, merged.max_row)
        if right <= columns:
            following = [cell.row_index for cell in filled_cells(report.sheet, row_min=last + 1) if cell.has_data()]
            last = min(following, default=rows + 1) - 1
        return first, left, last, right - 1

    def pictures(self, report: Report) -> list[tuple[tuple[int, int, int, int], bytes | None]] | None:
        path = str(self.doc.path)
        if path.lower().endswith(".pdf"):
            return None
        cache = self.sheet_pictures
        if report.sheet.title not in cache:
            try:
                cache[report.sheet.title] = xls_pictures(path, report.sheet.title) if path.lower().endswith(".xls") else xlsx_pictures(path, report.sheet.title)
            except Exception:
                cache[report.sheet.title] = None
        return cache[report.sheet.title]

    def identity(self, witnesses: dict[str, dict[str, EvidenceSource]] | None = None) -> tuple[str, str]:
        ctx = self.tables.scope
        parts: set[str] = set()
        names: set[str] = set()
        if ctx.workbook is None:
            raise unable("原件未能读出表格，无法核实物料编号与名称。")
        for title in self.report_titles:
            for sheet in Table(ctx).find_sheets(title):
                for cell in filled_cells(sheet, row_max=6):
                    match = re.match(r"\s*(.+?)\s*[:：]\s*(.+)", cell_text(cell), re.S)
                    # "零件号/Subject Number" is the same field on the F-PU-207 form (product owner, 2026-12-04).
                    if match and compact(match.group(1)) in {compact("Part Number/零件号"), compact("零件号/Subject Number")}:
                        parts.add(match.group(2).strip())
                        site = self.tables.cite(sheet, cell.row_index, cell.col_index)
                        if witnesses is not None:
                            witnesses.setdefault("part", {}).setdefault(match.group(2).strip(), site)
                    if match and compact(match.group(1)) == compact("Part Name/零件名称"):
                        names.add(match.group(2).strip())
                        site = self.tables.cite(sheet, cell.row_index, cell.col_index)
                        if witnesses is not None:
                            witnesses.setdefault("name", {}).setdefault(match.group(2).strip(), site)
                    if match and witnesses is not None and compact(match.group(1)) in {"图纸版本", "图纸版次", "drawingrevision", "drawingrevision/图纸版本", "图纸版本/drawingrevision"}:
                        # A form's own version or the report revision is not a drawing revision.
                        site = self.tables.cite(sheet, cell.row_index, cell.col_index)
                        witnesses.setdefault("drawing_revision", {}).setdefault(match.group(2).strip(), site)
        return "、".join(sorted(parts)) or "未写", "、".join(sorted(names)) or "未写"

    def release(self, item: Any, report_part: str) -> tuple[str, str, str, bool] | None:
        """Read the *subject* cell of a native, single-page C Sample Release Report, never a name or a remark.
        Other layouts, multiple subjects and scans cannot exclude coverage."""
        import fitz

        path = Path(str(item.file_url))
        if path.suffix.lower() != ".pdf":
            return None
        with fitz.open(str(path)) as document:
            if len(document) != 1 or scanned_pages(str(path)):
                return None
            page = document[0]
            obscured: list[fitz.Rect] = []
            report_text = printed_text(page, obscured=obscured)
            if "csamplereleasereport" not in compact(report_text):
                return None
            matches, supplier, remark, approved, uaes = [], "", "", False, False
            for table in page.find_tables().tables:
                rows = printed_table(page, table)
                if not rows or not any("csamplereleasereport" in compact(value) for value in rows[0]):
                    continue
                for index, row in enumerate(rows):
                    for col, label in enumerate(row[:-1]):
                        if label is None:
                            continue
                        if compact(label) in {"联合汽车电子有限公司", "联合汽车电子有限公司unitedautomotiveelectronicsystemsco.,ltd"}:
                            uaes = True
                        if compact(label) == "公司名称name":
                            supplier = (row[col + 1] or "").strip()
                            if supplier and (box := table.rows[index].cells[col + 1]):
                                self.tables.reads.record(native_pdf_locator(page, box), supplier, version_of(item))
                        if "uaesconditionofapproval/remark" in compact(label):
                            # Separate the printed footer from the customer remark, not arbitrary document words.
                            comment = re.split(r"UAES\s+Condition\s+of\s+approval\s*/\s*remark", label, flags=re.I)[-1]
                            remark = re.split(r"组长\s*[:：]|Team Leader", comment, flags=re.I)[0].strip()
                            remark = re.sub(r"\s*\d{4}[./-]\d{1,2}[./-]\d{1,2}\s*$", "", remark).strip()
                            box = table.rows[index].cells[col]
                            if box and remark:
                                self.tables.reads.record(native_pdf_locator(page, box), remark, version_of(item))
                        signature = re.search(r"批准\s*[:：]\s*([^\s:：]+\s+\d{4}[-/.]\d{1,2}[-/.]\d{1,2})", label)
                        if signature and (box := table.rows[index].cells[col]):
                            # A bilingual cell's extracted row order can differ from its native PDF text.
                            original = printed_text(page, box).rstrip("\n")
                            if "批准" in original and compact(signature[1]) in compact(original):
                                approved = True
                                self.tables.reads.record(native_pdf_locator(page, box), original, version_of(item))
                        if compact(label).rstrip(".") not in {"零件号", "partno", "partnumber", "零件号partno", "零件号partnumber"}:
                            continue
                        part = (row[col + 1] or "").strip()
                        box = table.rows[index].cells[col + 1]
                        # Only a single identifier in the labelled field establishes a subject. Keep
                        # case, punctuation and leading zeros; the clause prescribes no numbering series.
                        if not box or not re.fullmatch(r"[^\W_]+(?:[-._][^\W_]+)*", part) or compact(part) in PLACEHOLDERS | HOLLOW:
                            return None
                        matches.append((part, box))
            if len(matches) != 1:
                return None
            part, box = matches[0]
            # If the field names a different part but the release also mentions the target,
            # it may cover more than one part. Don't infer non-coverage from the heading alone.
            if report_part and report_part != part and (obscured or re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(report_part)}(?![A-Za-z0-9_.-])", report_text)):
                return None
            self.tables.reads.record(native_pdf_locator(page, box), part, version_of(item))
            return part, supplier, remark, approved and uaes

    def supplier(self, report: Report) -> str | None:
        names = set()
        for cell in filled_cells(report.sheet, row_max=report.header):
            match = re.fullmatch(r"\s*(?:Supplier\s*/\s*供应商|供应商(?:名称)?|Supplier)\s*[:：]\s*(.+?)\s*", cell_text(cell), re.I)
            if match:
                names.add(match[1])
                self.tables.cite(report.sheet, cell.row_index, cell.col_index)
        return names.pop() if len(names) == 1 else None

    def inline_review(self, report: Report, row: int) -> Literal["signed", "unknown"] | None:
        """The row's own “顾客工程师” column: "signed" when a handwritten signature is seen there, "unknown" when
        something is there (a typed name, an unread picture) but no signature is established, None when empty."""
        state: Literal["signed", "unknown"] | None = None
        for header in filled_cells(report.sheet, row_max=report.header + 1):
            if not re.search(r"顾客工程师|客户工程师|customer\s+engineer", cell_text(header), re.I):
                continue
            col = header.col_index
            if report.sheet.cell(row, col).has_data():
                self.tables.cite(report.sheet, row, col)
                state = "unknown"
            pictures = self.pictures(report)
            if pictures is None:
                return "unknown"
            for (top, left, bottom, right), data in pictures:
                if not (top <= row <= bottom and left <= col <= right):
                    continue
                if any(top <= other.row_index <= bottom and other.row_index != row for other in report.rows):
                    state = "unknown"
                    continue
                if self.picture(data, report.sheet.title, (top, left, bottom, right)).handwritten_signature is True:
                    self.tables.reads.record({"kind": "xlsx_range", "sheet": report.sheet.title, "start": ref(top, left), "end": ref(bottom, right)}, "顾客工程师栏的签名", visual=True)
                    return "signed"
                state = "unknown"
        return state

    def states_exceedance(self, report: Report, row: int, columns: set[int]) -> bool:
        """Whether the row itself states that it is out of tolerance (e.g. “超差0.06”), outside the requirement and readings."""
        for cell in filled_cells(report.sheet, row_min=row, row_max=row):
            if cell.col_index in columns:
                continue
            if re.search(rf"(?:^|[\s,，;；])(?:超差|超出公差|超公差|out\s+of\s+tolerance)(?:量|值)?\s*[:：]?\s*{_NUMBER}", cell_text(cell), re.I):
                self.tables.cite(report.sheet, row, cell.col_index)
                return True
        return False

    def picture(self, data: bytes | None, sheet: str, box: tuple[int, int, int, int]) -> SignaturePicture:
        if data not in self.picture_facts:
            image = picture_png(data)
            frame = visual_frame(ExcelRange(sheet=sheet, start=ref(box[0], box[1]), end=ref(box[2], box[3])), version=self.doc.file_version_id)
            self.picture_facts[data] = (
                transcribe([image], PICTURE_PROMPT, SignaturePicture, frames=(frame,)) if image else SignaturePicture(handwritten_signature=None, ink_seal=None, issuer=None, seal_type=None)
            )
        return self.picture_facts[data]
