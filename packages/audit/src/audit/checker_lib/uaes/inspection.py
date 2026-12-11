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
from typing import Any, Literal

from documents.excel.pictures import xls_pictures, xlsx_pictures
from documents.files.text_rows import scanned_pages
from documents.original import Original
from documents.pdf import PdfSpec
from documents.table.address import ref

from audit.checker_lib.uaes.diagnostic_sites import native_pdf_locator
from audit.checker_lib.uaes.resources.inspection import CUSTOMER_MARKERS, OK_VALUES, REJECT_VALUES, SIGNATURE_MARKERS
from audit.checker_lib.uaes.tables import HOLLOW, PLACEHOLDERS, TableFacts, cell_text, filled_cells, open_tables, required_section, sheet_extent
from audit.clauses import Finish
from audit.contracts import EvidenceSource, GroupContextInput
from audit.engine.rule_engine import Decision, Sheet, Table
from audit.engine.rule_engine.context import unable
from audit.engine.rule_engine.contracts import RuleResource
from audit.tools.batch import version_of
from audit.tools.compare import Interval, compact
from audit.tools.read import evidence_source
from audit.tools.visual import transcribe

_NUMBER = r"[-+]?\d+(?:\.\d+)?"


def unfilled(value: Any) -> bool:
    """A cell holding only “/”: nothing was filled in, not a reading (IR:1)."""
    return isinstance(value, str) and unicodedata.normalize("NFKC", value).strip() == "/"


_GEOMETRIC = ("◎", "⊥", "○", "⌖", "∥", "//", "⌒", "⌓", "↗", "⏥", "⌯", "▱")


def numeric_text(value: Any) -> str:
    text = unicodedata.normalize("NFKC", "" if value is None else str(value))
    return text.replace("〈", "<").replace("〉", ">").replace("≦", "≤").replace("≧", "≥")


def limits(requirement: Any) -> Interval | None:
    """The range a requirement as written on the report allows; None when it states no readable range."""
    if isinstance(requirement, (int, float)):
        return None
    text = numeric_text(requirement).strip()
    match = re.search(rf"[(]\s*({_NUMBER})\s*[-~～]\s*({_NUMBER})\s*[)]", text)
    if match and not re.search(r"[±]", text):
        return Interval(float(match.group(1)), float(match.group(2)))
    comparator = rf"(≤|<=|<|≥|>=|>)\s*({_NUMBER})"
    terms = list(re.finditer(comparator, text))
    if terms:
        # Consume the whole expression. In particular, do not take the first half of a disjunction as a limit.
        prefix = text[: terms[0].start()].strip().rstrip(":").strip().casefold()
        if prefix not in {"", "要求", "requirement"} or text[terms[-1].end() :].strip() not in {"", "%", "°"}:
            return None
        if any(not re.fullmatch(r"\s*(?:且|并且|和|and|[,，;；&])\s*", text[a.end() : b.start()], re.I) for a, b in zip(terms, terms[1:])):
            return None
        lower, upper = (-math.inf, False), (math.inf, False)
        for term in terms:
            sign, value = term[1], float(term[2])
            if sign in ("<", "<=", "≤"):
                upper = min(upper, (value, sign == "<"), key=lambda bound: (bound[0], not bound[1]))
            else:
                lower = max(lower, (value, sign == ">"))
        if lower[0] > upper[0] or lower[0] == upper[0] and (lower[1] or upper[1]):
            return None
        return Interval(lower[0], upper[0], lower[1], upper[1])
    if any(text.startswith(symbol) for symbol in _GEOMETRIC):
        match = re.match(rf"^\D*?({_NUMBER})", text)
        return Interval(0.0, float(match.group(1))) if match else None
    match = re.match(rf"^R[az]\s*max\s*({_NUMBER})", text, re.I)
    if match:
        return Interval(0.0, float(match.group(1)))
    # A tolerance value followed by datum letters ("Φ0.1A-B G", "0.1MA-BC", "0.15 丨K") is a geometric tolerance zone.
    match = re.fullmatch(rf"[ΦφØø]?\s*({_NUMBER})\s*[丨|]?\s*([A-Z](?:[\s\-丨|]*[A-Z])*)", text)
    if match:
        return Interval(0.0, float(match.group(1)))
    body = re.sub(r"^\*?\s*(?:\d+\s*[*xX×]\s*)?[ΦφØøR]?\s*", "", text)
    body = re.sub(r"\s*\*\s*\d+(?:\.\d+)?\s*°\s*$", "", body).strip()
    match = re.fullmatch(rf"({_NUMBER})\s*±\s*({_NUMBER})", body)
    if match:
        nominal, tolerance = float(match.group(1)), abs(float(match.group(2)))
        return Interval(nominal - tolerance, nominal + tolerance)
    match = re.fullmatch(rf"(\d+(?:\.\d+)?)\s*({_NUMBER})\s*/\s*({_NUMBER})", body)
    if match:
        nominal, first, second = (float(item) for item in match.groups())
        return Interval(nominal + min(first, second), nominal + max(first, second))
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*\+\s*(\d+(?:\.\d+)?)", body)
    if match:
        nominal, tolerance = float(match.group(1)), float(match.group(2))
        return Interval(nominal, nominal + tolerance)
    return None


def bare(requirement: Any) -> bool:
    """A nominal written without any tolerance ("49.2", "40°", "6"): the report states no interval for it."""
    if isinstance(requirement, (int, float)):
        return True
    return bool(re.fullmatch(rf"[ΦφØøR]?\s*{_NUMBER}\s*°?", numeric_text(requirement).strip()))


def reading(value: Any, number_format: str, percent: bool) -> tuple[float, float] | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value) * (100 if percent and "%" in number_format else 1)
        return number, number
    text = numeric_text(value).strip().rstrip("%").strip()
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
    evaluation_gap: str = ""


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
    "ink_seal：图片中有公司印章（公章、专用章等的印迹或其图像，电子章图片也算）为 true；品牌标志、表头 logo、签名、文字为 false；看不清为 null。"
    "issuer照录章面的公司全称，seal_type区分仅有公司名称的公章(company)、质量检验专用章(inspection)、其他专用章(other)。无法辨识则填null；不得判断效力。"
)


@contextmanager
def read_inspection(doc: Original, batch: GroupContextInput, *, resource: RuleResource, layouts: tuple[PdfSpec, ...], reports: dict[str, str]) -> Iterator[tuple[InspectionReports, Finish]]:
    with open_tables(doc, resource, layouts, tuple(reports)) as tables:
        yield InspectionReports(doc, batch, tables, reports), tables.finish


@dataclass
class InspectionReports:
    """Read requirements, measurements, signatures and item-specific permits for one ISIR."""

    doc: Original
    batch: GroupContextInput
    tables: TableFacts
    report_titles: dict[str, str]
    sheet_pictures: dict = field(default_factory=dict)
    picture_facts: dict = field(default_factory=dict)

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
            raise unable(f"原件第{'、'.join(map(str, unread))}页为扫描页（没有文字层），检查程序不读取扫描件，需人工复核。")

    def reports(self, title: str) -> list[Report]:
        ctx = self.tables.scope
        if ctx.workbook is None:
            return []
        found = []
        for sheet in Table(ctx).find_sheets(title, on_missing=Decision.IGNORE):
            # The four forms share the same columns. Their headers alone cannot identify a report.
            kinds = {name for name, english in self.report_titles.items() if compact(name) in compact(sheet.title) or english in compact(sheet.title)}
            if not kinds:
                for cell in filled_cells(sheet, row_max=10):
                    value = compact(cell_text(cell))
                    for name, english in self.report_titles.items():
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
            evaluation_gap = ""
            if merged and merged.max_col > merged.min_col:
                for column in range(merged.min_col, merged.max_col + 1):
                    label = compact(sheet.cell(merged.max_row + 1, column).value()).rstrip(".")
                    if label in OK_VALUES:
                        ok_column = column
                    elif label in REJECT_VALUES:
                        nok_column = column
                if ok_column is None or nok_column is None:
                    evaluation_gap = f"“{sheet.title}”Evaluation下未能定位OK与NOT OK两栏"
            else:
                ok_column = evaluation.header_col
            rows = list(section.rows(f"{title}序号", f"{title}要求"))
            found.append(Report(title, sheet, rows, band, ok_column, nok_column, header, evaluation_gap))
        return found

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
        return [row for row in report.rows if compact(row.value(f"{report.title}要求"))]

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
        for column in report.band:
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
            for sheet in Table(ctx).find_sheets(title, on_missing=Decision.IGNORE):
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
                                self.tables.reads.record(native_pdf_locator(page, box), supplier, version_of(item))
                        if "uaesconditionofapproval/remark" in compact(label):
                            # Separate the printed footer from the customer remark, not arbitrary document words.
                            comment = re.split(r"UAES\s+Condition\s+of\s+approval\s*/\s*remark", label, flags=re.I)[-1]
                            remark = re.split(r"组长\s*[:：]|Team Leader", comment, flags=re.I)[0].strip()
                            remark = re.sub(r"\s*\d{4}[./-]\d{1,2}[./-]\d{1,2}\s*$", "", remark).strip()
                            box = table.rows[index].cells[col]
                            if box and remark:
                                self.tables.reads.record(native_pdf_locator(page, box), remark, version_of(item))
                        signature = re.search(r"批准\s*[:：]\s*([^\s:：]+\s+\d{4}[-/.]\d{1,2}[-/.]\d{1,2})", label or "")
                        if signature and (box := table.rows[index].cells[col]):
                            # A bilingual cell's extracted row order can differ from its native PDF text.
                            original = page.get_text(clip=fitz.Rect(box))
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
            if report_part and report_part != part and re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(report_part)}(?![A-Za-z0-9_.-])", page.get_text()):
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
                if self.picture(data).get("handwritten_signature") is True:
                    self.tables.reads.record({"kind": "xlsx_range", "sheet": report.sheet.title, "start": ref(top, left), "end": ref(bottom, right)}, "顾客工程师栏的签名", visual=True)
                    return "signed"
                state = "unknown"
        return state

    def states_exceedance(self, report: Report, row: int, columns: set[int]) -> bool:
        """Whether the row itself states that it is out of tolerance (e.g. “超差0.06”), outside the requirement and readings."""
        for cell in filled_cells(report.sheet, row_min=row, row_max=row):
            if cell.col_index in columns:
                continue
            if re.search(r"超差|超出公差|超公差|out\s+of\s+tolerance", cell_text(cell), re.I):
                self.tables.cite(report.sheet, row, cell.col_index)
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
