"""UAES U01 clause checks."""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any

from documents.excel.pictures import xls_pictures, xlsx_pictures
from documents.files.text_rows import scanned_pages
from documents.original import Original

from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.resources import PER_PAGE, STITCHED, WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS, combine
from audit.checker_lib.uaes.tables import HOLLOW, PLACEHOLDERS, TableFacts, cell_text, filled_cells, open_tables, required_section, sheet_extent
from audit.clauses import Finish
from audit.contracts import GroupContextInput
from audit.engine.rule_engine import Decision, Sheet, Table
from audit.engine.rule_engine.context import unable
from audit.engine.rule_engine.contracts import ColumnModel, SectionModel, SheetModel
from audit.tools.batch import named_files, related_files, version_of
from audit.tools.compare import compact
from audit.tools.visual import transcribe

REPORTS = {"尺寸报告": "dimension", "材料报告": "material", "功能报告": "function", "可靠性报告": "reliability"}


SIGNATURE_MARKERS = ("Supplier responsible signature", "供应商负责人")


CUSTOMER_MARKERS = ("Customer", "客户负责人")


# IR:2: the whole-table marks that exempt the function and reliability reports.
EXEMPT_REPORTS = ("功能报告", "可靠性报告")


EXEMPT_MARKS = ("无此项要求", "不适用", "N/A", "无", "见总成级试验")


APPROVAL_KINDS = ("E11", "顾客工程批准")


APPROVAL_NAMES = ("顾客工程批准", "工程批准", "偏差", "OTS", "认可")


BUBBLE = ("气泡图", "气泡", "bubble")


def _report(title: str, english: str):
    sheet = SheetModel(canonical_name=title, include_keywords=(title, english))
    section = SectionModel(
        canonical_name=f"{title}区",
        sheet_name=title,
        header_anchors=(f"{title}序号", f"{title}要求", f"{title}评价"),
        header_hit=2,
        header_search_max_row=WHOLE_SHEET_ROWS,
        header_search_max_col=WHOLE_SHEET_COLS,
        row_anchors=(f"{title}序号",),
        row_stop_on_first_blank=False,
        row_max_blank_streak=WHOLE_SHEET_ROWS,
        row_stop_markers=SIGNATURE_MARKERS,
    )
    columns = (
        ColumnModel(canonical_name=f"{title}序号", section_name=section.canonical_name, aliases=("No.",)),
        ColumnModel(canonical_name=f"{title}要求", section_name=section.canonical_name, aliases=("Requirements/要求",)),
        ColumnModel(canonical_name=f"{title}供应商实测值", section_name=section.canonical_name, aliases=("Actual-Value Supplier/供应商实测值",)),
        ColumnModel(canonical_name=f"{title}评价", section_name=section.canonical_name, aliases=("Evaluation",)),
    )
    return sheet, section, columns


_PARTS = [_report(title, english) for title, english in REPORTS.items()]


INSPECTION = (tuple(part[0] for part in _PARTS), tuple(part[1] for part in _PARTS), tuple(column for part in _PARTS for column in part[2]))


_NUMBER = r"[-+]?\d+(?:\.\d+)?"


_GEOMETRIC = ("◎", "⊥", "○", "⌖", "∥", "//", "⌒", "⌓", "↗", "⏥", "⌯", "▱")


_MARKS = {"√", "✓", "✔", "☑", "×", "x", "■", "●"}


_PASSED = {"ok"}


_REJECTED = {"notok", "nok", "ng"}


@dataclass(frozen=True)
class Limits:
    lower: float
    upper: float
    lower_open: bool = False
    upper_open: bool = False

    def holds(self, low: float, high: float) -> bool | None:
        inside = (low > self.lower or (low == self.lower and not self.lower_open)) and (high < self.upper or (high == self.upper and not self.upper_open))
        outside = high < self.lower or (high == self.lower and self.lower_open) or low > self.upper or (low == self.upper and self.upper_open)
        return True if inside else False if outside else None


def _text(value: Any) -> str:
    text = unicodedata.normalize("NFKC", "" if value is None else str(value))
    return text.replace("〈", "<").replace("〉", ">").replace("≦", "≤").replace("≧", "≥")


def limits(requirement: Any) -> Limits | None:
    """The range a requirement as written on the report allows; None when it states no readable range."""
    if isinstance(requirement, (int, float)):
        return None
    text = _text(requirement).strip()
    match = re.search(rf"[(]\s*({_NUMBER})\s*[-~～]\s*({_NUMBER})\s*[)]", text)
    if match and not re.search(r"[±]", text):
        return Limits(float(match.group(1)), float(match.group(2)))
    match = re.search(rf"(≤|<=|<|≥|>=|>)\s*({_NUMBER})", text)
    if match:
        sign, bound = match.group(1), float(match.group(2))
        if sign in {"≤", "<="}:
            return Limits(-math.inf, bound)
        if sign == "<":
            return Limits(-math.inf, bound, upper_open=True)
        return Limits(bound, math.inf, lower_open=sign == ">")
    if any(text.startswith(symbol) for symbol in _GEOMETRIC):
        match = re.match(rf"^\D*?({_NUMBER})", text)
        return Limits(0.0, float(match.group(1))) if match else None
    match = re.match(rf"^R[az]\s*max\s*({_NUMBER})", text, re.I)
    if match:
        return Limits(0.0, float(match.group(1)))
    # A tolerance value followed by datum letters ("Φ0.1A-B G", "0.1MA-BC", "0.15 丨K") is a geometric tolerance zone.
    match = re.fullmatch(rf"[ΦφØø]?\s*({_NUMBER})\s*[丨|]?\s*([A-Z](?:[\s\-丨|]*[A-Z])*)", text)
    if match:
        return Limits(0.0, float(match.group(1)))
    body = re.sub(r"^\*?\s*(?:\d+\s*[*xX×]\s*)?[ΦφØøR]?\s*", "", text)
    body = re.sub(r"\s*\*\s*\d+(?:\.\d+)?\s*°\s*$", "", body).strip()
    match = re.fullmatch(rf"({_NUMBER})\s*±\s*({_NUMBER})", body)
    if match:
        nominal, tolerance = float(match.group(1)), abs(float(match.group(2)))
        return Limits(nominal - tolerance, nominal + tolerance)
    match = re.fullmatch(rf"(\d+(?:\.\d+)?)\s*({_NUMBER})\s*/\s*({_NUMBER})", body)
    if match:
        nominal, first, second = (float(item) for item in match.groups())
        return Limits(nominal + min(first, second), nominal + max(first, second))
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*\+\s*(\d+(?:\.\d+)?)", body)
    if match:
        nominal, upper = float(match.group(1)), float(match.group(2))
        return Limits(nominal, nominal + upper)
    return None


def bare(requirement: Any) -> bool:
    """A nominal written without any tolerance ("49.2", "40°", "6"): the report states no interval for it."""
    if isinstance(requirement, (int, float)):
        return True
    return bool(re.fullmatch(rf"[ΦφØøR]?\s*{_NUMBER}\s*°?", _text(requirement).strip()))


def reading(value: Any, number_format: str, percent: bool) -> tuple[float, float] | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value) * (100 if percent and "%" in number_format else 1)
        return number, number
    text = _text(value).strip().rstrip("%").strip()
    if re.fullmatch(_NUMBER, text):
        return float(text), float(text)
    match = re.fullmatch(rf"(≤|<=|<)\s*({_NUMBER})", text)
    if match:
        return -math.inf, float(match.group(2))
    match = re.fullmatch(rf"(≥|>=|>)\s*({_NUMBER})", text)
    if match:
        return float(match.group(2)), math.inf
    return None


@dataclass
class Report:
    title: str
    sheet: Sheet
    rows: list
    band: list[int]
    ok_column: int | None
    nok_column: int | None
    header: int


PICTURE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["handwritten_signature", "ink_seal", "issuer", "seal_type"],
    "properties": {
        "handwritten_signature": {"type": ["boolean", "null"]},
        "ink_seal": {"type": ["boolean", "null"]},
        "issuer": {"type": ["string", "null"]},
        "seal_type": {"enum": ["company", "inspection", "other", "unclear", None]},
    },
}


PICTURE_PROMPT = (
    "这是样品检验报告工作表“供应商负责人”签署区中嵌入的一张图片。请只描述图片本身，不判断是否合格。\n"
    "handwritten_signature：图片中有手写笔迹的签名为 true；只有印刷体文字、印章、标志或空白为 false；看不清为 null。\n"
    "ink_seal：图片中有公司印章（公章、专用章等的印迹或其图像）为 true；品牌标志、表头 logo、签名、文字为 false；看不清为 null。"
    "issuer照录章面的公司全称，seal_type区分仅有公司名称的公章(company)、质量检验专用章(inspection)、其他专用章(other)。无法辨识则填null；不得判断效力。"
)


FORMATS = frozenset({".xlsx", ".xlsm", ".xls", ".pdf"})


@contextmanager
def read_inspection(doc: Original, batch: GroupContextInput) -> Iterator[tuple[InspectionReports, Finish]]:
    with open_tables(doc, combine(INSPECTION), (STITCHED, PER_PAGE), tuple(REPORTS)) as tables:
        yield InspectionReports(doc, batch, tables), tables.finish


@dataclass
class InspectionReports:
    """Read requirements, measurements, signatures and item-specific permits for one ISIR."""

    doc: Original
    batch: GroupContextInput
    tables: TableFacts
    sheet_pictures: dict = field(default_factory=dict)
    picture_facts: dict = field(default_factory=dict)

    def embedded_drawings(self):
        book = self.tables.scope.workbook
        if book is None:
            raise unable("原件未能读出表格，无法核实内部气泡图。")
        sheets = [sheet.title for sheet in book.worksheets if any(compact(word) in compact(sheet.title) for word in BUBBLE)]
        self.cite_sheet_names()
        return sheets

    def cite_sheet_names(self) -> None:
        if self.doc.path.suffix.lower() != ".pdf" and self.tables.scope.workbook is not None:
            for sheet in self.tables.scope.workbook.worksheets:
                self.tables.reads.record({"kind": "xlsx_range", "sheet": sheet.title, "start": "A1", "end": "A1", "fact": "worksheet_title"}, sheet.title)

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

    def readable(self) -> None:
        if unread := scanned_pages(str(self.doc.path)):
            raise unable(f"原件第{'、'.join(map(str, unread))}页为扫描页（没有文字层），检查程序不读取扫描件，需人工复核。")

    def reports(self, title: str) -> list[Report]:
        ctx = self.tables.scope
        if ctx.workbook is None:
            return []
        found = []
        for sheet in Table(ctx).find_sheets(title, on_missing=Decision.IGNORE):
            # The four forms share the same columns. Their headers alone cannot identify a report.
            kinds = {name for name, english in REPORTS.items() if compact(name) in compact(sheet.title) or english in compact(sheet.title)}
            if not kinds:
                for cell in filled_cells(sheet, row_max=10):
                    value = compact(cell_text(cell))
                    for name, english in REPORTS.items():
                        if value in {compact(name), english, english + "report", name + english, english + name, name + english + "report", english + "report" + name}:
                            kinds.add(name)
                            self.tables.cite(sheet, cell.row_index, cell.col_index)
            if kinds and title not in kinds:
                continue
            if kinds != {title}:
                raise unable(f"工作表“{sheet.title}”有检验报告通用表头，尚不能确认所属分部。")
            section = required_section(sheet, f"{title}区")
            header = section.resolved.header_row
            supplier = section.column(f"{title}供应商实测值")
            merged = ctx.ops.get_detailed_merge_info(sheet.ws, header, supplier.header_col)
            band = list(range(supplier.header_col, (merged.max_col if merged else supplier.header_col) + 1))
            evaluation = section.column(f"{title}评价")
            merged = ctx.ops.get_detailed_merge_info(sheet.ws, header, evaluation.header_col)
            ok_column = nok_column = None
            if merged and merged.max_col > merged.min_col:
                for column in range(merged.min_col, merged.max_col + 1):
                    label = compact(sheet.cell(merged.max_row + 1, column).value()).rstrip(".")
                    if label in _PASSED:
                        ok_column = column
                    elif label in _REJECTED:
                        nok_column = column
                if ok_column is None or nok_column is None:
                    raise unable(f"“{sheet.title}”Evaluation下未能定位OK与NOT OK两栏，检查程序未能读取，需人工复核。")
            else:
                ok_column = evaluation.header_col
            rows = list(section.rows(f"{title}序号", f"{title}要求"))
            found.append(Report(title, sheet, rows, band, ok_column, nok_column, header))
        return found

    def all_reports(self) -> tuple[list[Report], list[str]]:
        ctx = self.tables.scope
        found, missing = [], []
        for title in REPORTS:
            reports = self.reports(title)
            if not reports:
                missing.append(title)
            found.extend(reports)
        if missing:
            self.cite_sheet_names()
        if missing and (ctx.workbook is None or scanned_pages(str(self.doc.path))):
            raise unable(f"PDF原件未能读出表格，尚不能确认是否包含{'、'.join(missing)}，需人工复核。")
        return found, missing

    @staticmethod
    def requirement_rows(report: Report) -> list:
        return [row for row in report.rows if compact(row.value(f"{report.title}要求"))]

    def exemption(self, report: Report) -> str | None:
        """IR:2's whole-table mark of a function or reliability report: its text, written in the header or first row."""
        if report.title not in EXEMPT_REPORTS:
            return None
        rows = [report.header, report.header + 1, *(row.row_index for row in report.rows[:1])]
        marks = [compact(mark) for mark in EXEMPT_MARKS]
        for row in dict.fromkeys(rows):
            for cell in filled_cells(report.sheet, row_min=row, row_max=row):
                written = cell_text(cell)
                if compact(written) in marks or any(len(mark) > 2 and mark in compact(written) for mark in marks):
                    self.tables.cite(report.sheet, row, cell.col_index)
                    return written
        return None

    def verdict(self, report: Report, row: int) -> bool | None:
        assert report.ok_column is not None
        chosen = compact(report.sheet.cell(row, report.ok_column).value()).rstrip(".")
        if report.nok_column is None:
            return True if chosen in _PASSED else False if chosen in _REJECTED else None
        rejected = compact(report.sheet.cell(row, report.nok_column).value()).rstrip(".")
        if rejected in _REJECTED or rejected in _MARKS:
            return False
        if rejected:
            return None
        return True if chosen in _PASSED or chosen in _MARKS else None

    def ranges(self, report: Report, row: Any) -> tuple[list[tuple[str, int]], list[Place], list[float]]:
        """(readings outside the requirement's range, readings or requirement that could not be read, readings inside)."""
        requirement = row.value(f"{report.title}要求")
        where = f"“{report.sheet.title}”第{row.row_index}行"
        asked = row.columns[f"{report.title}要求"].header_col
        range_ = limits(requirement)
        if range_ is None:
            return [], [] if bare(requirement) or not re.search(r"\d", _text(requirement)) else [Place.of(f"{where}要求“{requirement}”的范围未能读取", report.sheet, row.row_index, asked)], []
        percent = "%" in _text(requirement)
        outside, unknown, values = [], [], []
        for column in report.band:
            cell = report.sheet.cell(row.row_index, column)
            if not cell.has_data():
                continue
            interval = reading(cell.value(), cell.number_format(), percent)
            if interval is None:
                unknown.append(Place.of(f"{where}实测值“{cell.value()}”未能读取为数值", report.sheet, row.row_index, column))
                continue
            held = range_.holds(*interval)
            if held is False:
                outside.append((str(cell.value()), column))
            elif held is None:
                unknown.append(Place.of(f"{where}实测值“{cell.value()}”尚不能确定是否在要求“{requirement}”内", report.sheet, row.row_index, column))
            values.append(interval[1])
        return outside, unknown, values

    def approvals(self) -> list[Any]:
        typed = related_files(self.batch, self.doc.file_version_id, APPROVAL_KINDS, customer="UAES")
        named = named_files(self.batch, self.doc.file_version_id, APPROVAL_NAMES)
        return list({item.audit_id: item for item in [*typed, *named]}.values())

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

    def identity(self) -> tuple[str, str]:
        ctx = self.tables.scope
        parts: set[str] = set()
        names: set[str] = set()
        if ctx.workbook is None:
            raise unable("原件未能读出表格，无法核实物料编号与名称。")
        for title in REPORTS:
            for sheet in Table(ctx).find_sheets(title, on_missing=Decision.IGNORE):
                for cell in filled_cells(sheet, row_max=6):
                    match = re.match(r"\s*(.+?)\s*[:：]\s*(.+)", cell_text(cell), re.S)
                    if match and compact(match.group(1)) == compact("Part Number/零件号"):
                        parts.add(match.group(2).strip())
                        self.tables.cite(sheet, cell.row_index, cell.col_index)
                    if match and compact(match.group(1)) == compact("Part Name/零件名称"):
                        names.add(match.group(2).strip())
                        self.tables.cite(sheet, cell.row_index, cell.col_index)
        return "、".join(sorted(parts)) or "未写", "、".join(sorted(names)) or "未写"

    def release(self, item: Any, report_part: str) -> tuple[str, str, str, bool] | None:
        """Read the *subject* cell of a native, single-page C Sample Release Report, never a name or a remark.
        Other layouts, multiple subjects and scans cannot exclude coverage."""
        import fitz

        path = Path(str(item.file_url))
        if path.suffix.lower() != ".pdf":
            return None
        metadata = getattr(item, "file_metadata", None) or {}
        expected = metadata.get("source_sha256") or metadata.get("sha256")
        if expected and hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise OSError("本轮冻结关联资料已变化，不能完成本项核对。")
        with fitz.open(str(path)) as document:
            if len(document) != 1 or scanned_pages(str(path)):
                return None
            page = document[0]
            if "csamplereleasereport" not in compact(page.get_text()):
                return None
            matches, supplier, remark, approved, uaes = [], "", "", False, False
            for table in page.find_tables().tables:
                rows = table.extract()
                if not rows or not any("csamplereleasereport" in compact(value) for value in rows[0]):
                    continue
                for index, row in enumerate(rows):
                    for col, label in enumerate(row[:-1]):
                        if compact(label) in {"联合汽车电子有限公司", "联合汽车电子有限公司unitedautomotiveelectronicsystemsco.,ltd"}:
                            uaes = True
                        if compact(label) == "公司名称name":
                            supplier = (row[col + 1] or "").strip()
                            if supplier and (box := table.rows[index].cells[col + 1]):
                                self.tables.reads.record({"kind": "pdf_region", "page": 1, "bbox": list(box)}, supplier, version_of(item))
                        if "uaesconditionofapproval/remark" in compact(label):
                            # Separate the printed footer from the customer remark, not arbitrary document words.
                            comment = re.split(r"UAES\s+Condition\s+of\s+approval\s*/\s*remark", label, flags=re.I)[-1]
                            remark = re.split(r"组长\s*[:：]|Team Leader", comment, flags=re.I)[0].strip()
                            remark = re.sub(r"\s*\d{4}[./-]\d{1,2}[./-]\d{1,2}\s*$", "", remark).strip()
                            box = table.rows[index].cells[col]
                            if box and remark:
                                self.tables.reads.record({"kind": "pdf_region", "page": 1, "bbox": list(box)}, remark, version_of(item))
                        if re.search(r"批准\s*[:：]\s*[^\s:：]+\s+\d{4}[-/.]\d{1,2}[-/.]\d{1,2}", label or ""):
                            approved = True
                            if box := table.rows[index].cells[col]:
                                self.tables.reads.record({"kind": "pdf_region", "page": 1, "bbox": list(box)}, label, version_of(item))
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
            if report_part and report_part != part and re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(report_part)}(?![A-Za-z0-9_.-])", page.get_text()):
                return None
            self.tables.reads.record({"kind": "pdf_region", "page": 1, "bbox": list(box)}, part, version_of(item))
            return part, supplier, remark, approved and uaes

    def supplier(self, report: Report) -> str | None:
        names = set()
        for cell in filled_cells(report.sheet, row_max=report.header):
            match = re.fullmatch(r"\s*(?:Supplier\s*/\s*供应商|供应商(?:名称)?|Supplier)\s*[:：]\s*(.+?)\s*", cell_text(cell), re.I)
            if match:
                names.add(match[1])
                self.tables.cite(report.sheet, cell.row_index, cell.col_index)
        return names.pop() if len(names) == 1 else None

    def inline_review(self, report: Report, row: int) -> bool:
        # A named engineer on the offending row is not an explicit acceptance or denial (#r4.1).
        for header in filled_cells(report.sheet, row_max=report.header + 1):
            if not re.search(r"顾客工程师|客户工程师|customer\s+engineer", cell_text(header), re.I):
                continue
            col = header.col_index
            if report.sheet.cell(row, col).has_data():
                self.tables.cite(report.sheet, row, col)
                return True
            pictures = self.pictures(report)
            if pictures is None or any(top <= row <= bottom and left <= col <= right for (top, left, bottom, right), _ in pictures):
                return True
        return False

    def picture(self, data: bytes | None) -> dict[str, Any]:
        cache = self.picture_facts
        key = hashlib.sha256(data or b"").hexdigest()
        if key not in cache:
            if data is None:
                cache[key] = {"handwritten_signature": None, "ink_seal": None}
            else:
                from PIL import Image

                output = BytesIO()
                with Image.open(BytesIO(data)) as image:
                    image.convert("RGB").save(output, format="PNG")
                cache[key] = transcribe([output.getvalue()], PICTURE_PROMPT, PICTURE_SCHEMA)
        return cache[key]
