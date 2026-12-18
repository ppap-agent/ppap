"""Physical observations from capability reports and related tables."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import fitz
from documents.files.printed import printed_text, printed_words
from documents.table.address import ref
from openpyxl.utils.cell import coordinate_to_tuple

from audit.checker_lib.uaes.diagnostic_sites import checked_text_range, examined_range, native_pdf_locator, native_range_site, verifiable_range
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.identity import DRAWING_NUMBER_LABELS, labelled_number
from audit.checker_lib.uaes.materials import drawing_pages
from audit.checker_lib.uaes.resources import capability, combine, pgqp1
from audit.checker_lib.uaes.resources.capability import _NAME, _TOL, DIRECTORY_SECTION, DRAWING, EXACT_COLUMNS
from audit.checker_lib.uaes.table_read import TableRead, read_tables
from audit.checker_lib.uaes.tables import sheet_extent
from audit.checker_lib.uaes.visual import transcribe_field
from audit.checker_lib.uaes.workbook_drawings import drawing_regions
from audit.contracts import AuditInput, EvidenceSource
from audit.engine.rule_engine import ReadAbort, RuleContext, Sheet, Table
from audit.engine.rule_engine.context import unable
from audit.tools.audit_diagnostics import LocatedComponents, operand_sources
from audit.tools.batch import has_unavailable_counterpart
from audit.tools.compare import compact
from audit.tools.quantity_ir import TextAt, parse_spec
from audit.tools.read import evidence_source, worksheets
from audit.tools.records import single
from audit.tools.row_fields import header_roles, split_unit_header
from audit.tools.scan_transcription import TRANSCRIBED, UNREADABLE

_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


@dataclass(frozen=True)
class StudyRegion:
    original: EvidenceSource
    area: str
    graphics: tuple[str, ...]
    statistics: tuple[tuple[str, str], ...]
    text: str
    graphic_labels: tuple[str, ...] | None


@dataclass(frozen=True)
class SampleCount:
    """Bounds on one report's reading count, with the original evidence for them."""

    sources: tuple[EvidenceSource, ...] = ()
    minimum: int = 0
    maximum: int | None = None

    def excludes(self, number: int | Decimal) -> bool:
        return number < self.minimum or (self.maximum is not None and number > self.maximum)


@dataclass
class Report:
    """One capability certification report: each index read as a number, or why it could not be."""

    where: str
    values: dict[str, Decimal] = field(default_factory=dict)
    gaps: dict[str, str] = field(default_factory=dict)
    # A located result field has a written value that cannot be read as a measurement.
    errors: dict[str, str] = field(default_factory=dict)
    # A standalone grid identifies a report even without a statistics section.
    grid: SampleCount | None = None
    only_cpk: bool = False
    cells: dict[str, tuple[Sheet, int, int]] = field(default_factory=dict)
    originals: dict[str, EvidenceSource] = field(default_factory=dict)
    # Receipt for the scanned statistics table/page, not an imaginary slot for a missing Ppk.
    ppk_scope: EvidenceSource | None = None


def _placed(text: str, *places: str) -> str:
    """`text` remembering the cell of the first of `places` that remembers one."""
    cell = next((place.cell for place in places if isinstance(place, Place) and place.cell is not None), None)
    return text if cell is None else Place.of(text, *cell)


_PGQP1 = "E12"


_EMPTY = {"", "/", "-", "—", "na", "n/a", "无"}


# A stated planned sample count, printed adjacent to its own label.
_PLANNED = ("规定样本数", "规定样本量", "计划样本数", "计划样本量", "plannedsamplesize", "requiredsamplesize")


_DRAWING = ("图纸", "drawing")


def _inside(rect: Any, cell: tuple[float, float, float, float], margin: float = 1.0) -> bool:
    """Whether a drawn path lies within a cell's interior, clear of the rulings on its borders."""
    return rect.x0 > cell[0] + margin and rect.x1 < cell[2] - margin and rect.y0 > cell[1] + margin and rect.y1 < cell[3] - margin


def _text_count(raw: Any) -> Decimal | None:
    if isinstance(raw, bool) or not re.fullmatch(r"\d+(?:\.0+)?", str(raw).strip()):
        return None
    return Decimal(str(raw).strip())


# These are document labels, not inferred classifications of a filename or an operation.
# "部品番号 Part No." is the Japanese/English form of 零件号 (product owner, 2026-12-04).

_PART = ("零件号码", "零件号", "Part No/零件号:", "Part number", "部品番号 Part No.")


_SET = ("报告组号", "报告套号", "总报告编号", "报告套件编号", "report set id", "master report number")

_STUDY_NAMES = ("特性名称", "Description", "尺寸编号")

# A part-number label's value must be a written part number (identity.labelled_number): 776 and A40 study pages print
# their part name 支架 under "Part number:", which states no part number; the drawing number never stands in for it.
_NUMBER_LABELS = frozenset(compact(label) for label in _PART)

# Printed field labels of the report heads (776/A40/V040 study pages, the 目录 head). Reading a labelled value stops at
# the next of these: an empty field is not filled from its neighbour's label.
_FIELD_LABELS = frozenset(
    compact(label)
    for label in (
        *_PART,
        *_SET,
        *_STUDY_NAMES,
        *DRAWING_NUMBER_LABELS,
        "Supplier",
        "納入者 Supplier",
        "Plant",
        "工場名　Plant",
        "Dept",
        "部門　Dept",
        "Date",
        "日付 Date",
        "Part description",
        "部品名称 Part description",
        "図面番号 Dwg. No.",
        "Eng. chg. level",
        "改訂番号 Eng. chg. level",
        "Tool number",
        "金型番号 Tool No.",
        "# Cavities",
        "キャビティNo. # Cavities",
        "詳細 Description",
        "Units",
        "単位 Units",
        "文件编号",
        "零件名称",
        "生产工艺",
    )
)


def solid_fill(cell) -> str | None:
    """The colour of a cell's solid fill as ARGB or "theme:<n>" (untinted theme colour); "" for any other colour, None for no fill."""
    fill = getattr(cell, "fill", None)
    if fill is None or fill.fill_type != "solid":
        return None
    color = fill.fgColor
    if getattr(color, "type", None) == "rgb" and isinstance(color.rgb, str):
        return color.rgb
    if getattr(color, "type", None) == "theme" and not color.tint:
        return f"theme:{color.theme}"
    return ""


_QUAL = {"定性", "目视", "纯目视", "外观目视", "qualitative", "visual"}


@dataclass
class _HeaderBand:
    rows: range
    roles: dict[str, set[int]] = field(default_factory=dict)

    def include(self, sheet: Sheet, row: int, labels: dict[int, tuple[str, ...]]) -> bool:
        """Only a vertical label can join another row to this heading."""
        linked = False
        for column, roles in labels.items():
            for role in roles:
                self.roles.setdefault(role, set()).add(column)
            merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, column)
            if merged and merged.max_row > row:
                linked = True
                self.rows = range(self.rows.start, max(self.rows.stop, merged.max_row + 1))
        return linked

    def columns(self, sheet: Sheet) -> dict[str, int]:
        if any(len(cols) != 1 for cols in self.roles.values()) or len({c for cols in self.roles.values() for c in cols}) != len(self.roles):
            raise unable(f"“{sheet.title}”第{self.rows.start}行表头与列不能唯一对应。")
        return {key: next(iter(matches)) for key, matches in self.roles.items()}


def _label_rows(sheet, aliases):
    cells = {(cell.row, cell.column): cell.value for _, row in sheet.written_rows() for cell in row if isinstance(cell.value, str)}
    return header_roles(cells, aliases, exact=aliases)


def header(sheet, aliases, required):
    """Prefer a complete row. A 2–3 row heading requires a vertically merged label."""
    hits: dict[int, dict[int, tuple[str, ...]]] = {}
    for index, hit_columns in _label_rows(sheet, aliases):
        found: dict[str, set[int]] = {}
        for column, roles in hit_columns.items():
            for role in roles:
                found.setdefault(role, set()).add(column)
        if all(key in found for key in required):
            return index, _HeaderBand(range(index, index + 1), found).columns(sheet)
        if hit_columns:
            hits[index] = hit_columns
    for first in sorted(hits):
        for depth in (2, 3):
            band = range(first, first + depth)
            if any(row not in hits for row in band):
                break
            heading = _HeaderBand(band)
            linked = False
            for row in band:
                if heading.include(sheet, row, hits[row]) and row < band[-1]:
                    linked = True
            if linked and all(key in heading.roles for key in required):
                return heading.rows[-1], heading.columns(sheet)
    return None


def header_mentions(sheet: Sheet, rows: range, columns: dict[str, int], term: str) -> bool:
    """Whether a header cell outside the located columns still names the field."""
    used = set(columns.values())
    wanted = compact(term)
    for row in sheet.ws.iter_rows(min_row=rows.start, max_row=rows[-1]):
        for cell in row:
            if cell.column not in used and isinstance(cell.value, str) and wanted in compact(cell.value):
                return True
    return False


def _aliases(sheet: Sheet, section: str):
    """Project the existing resource vocabulary while retaining duplicate physical positions."""
    resource = sheet.ctx.resource
    lead = f"{section}:"
    return {name.removeprefix(lead): column.aliases for name, column in resource.columns.items() if column.section_name == section and name.startswith(lead)}


def declared_header(sheet: Sheet, section: str, *required: str):
    return header(sheet, _aliases(sheet, section), required)


def summary_headers(sheet: Sheet, metrics: tuple[str, ...]):
    """Each result or goal table ends at the next heading, including an ambiguous one."""
    labels = _aliases(sheet, capability.SUMMARY_SECTION)
    spec_titles = {compact(alias) for alias in capability.COMBINED_SPEC_FIELDS}
    bands: list[_HeaderBand] = []
    for index, hits in _label_rows(sheet, labels):
        if not hits:
            continue
        # A vertical label can join a result tier even if the top tier already names a goal.
        if not bands or index not in bands[-1].rows:
            bands.append(_HeaderBand(range(index, index + 1)))
        elif "name" in bands[-1].roles:
            # A characteristic under a specification group describes the spec, not a second row identity.
            for col in [column for column, roles in hits.items() if roles == ("name",)]:
                parent = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, index - 1, col)
                if parent and parent.min_col < parent.max_col and compact(sheet.ws.cell(parent.min_row, parent.min_col).value) in spec_titles:
                    del hits[col]
        bands[-1].include(sheet, index, hits)
    tables = [band for band in bands if "name" in band.roles and band.roles.keys() & {"Cpk", "Ppk", "tCpk", "tPpk"}]
    for i, band in enumerate(tables):
        if any(metric in band.roles for metric in metrics):
            yield band, tables[i + 1].rows.start if i + 1 < len(tables) else None


def metric(value, *, target=False):
    text = compact(value)
    if target:
        # A written target ">1.67" (">" and "＞" alike after width folding) states the value 1.67; the clause compares "不低于".
        text = re.sub(r"^(?:≥|>=|>)", "", text)
    if re.fullmatch(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[-+]?\d+)?", text):
        return Decimal(text)
    return None


FORMATS = frozenset({".xlsx", ".xls", ".xlsm", ".pdf"})
TABLE_FORMATS = frozenset({".xlsx", ".xls", ".xlsm"})
PART_LABELS = _PART
PLAN_LAYOUTS = pgqp1.PDF_SPECS
REPORT_LAYOUTS = capability.PDF_SPECS
RESOURCE = combine(capability.DOCUMENT, pgqp1.DOCUMENT, capability.PGQP1_PROCESS, DRAWING, EXACT_COLUMNS)
MATCH_SHEETS = tuple(sheet.canonical_name for sheet in capability.DOCUMENT[0])


class ReportTableReads(TableRead):
    """Read original labelled cells, page indices, and positioned records without judging them."""

    transcribe = staticmethod(transcribe_field)

    @property
    def pdf(self) -> bool:
        return self.doc.path.suffix.lower() == ".pdf"

    def unreadable_pdf(self) -> bool:
        return self.pdf and (self.scope.workbook is None or bool(self.unread_pages()))

    def record_page(self, page: int, excerpt: str) -> EvidenceSource:
        """A fact read off a PDF page's text; a machine-transcribed page's excerpt says so."""
        visual = self.facts.transcribed_page(self.doc.file_version_id, page) is not None
        source = evidence_source(self.doc.file_version_id, {"kind": "pdf_page", "page": page}, f"{TRANSCRIBED}{excerpt}" if visual else excerpt, visual=visual)
        self.facts.reads.include((source,))
        return source

    def metric_source(self, report: Report, name: str) -> EvidenceSource | None:
        if source := report.originals.get(name):
            return source
        if ref := report.cells.get(name):
            try:
                return self.facts.cite(*ref)
            except ReadAbort as stop:
                if not stop.unread:
                    raise
        return None

    def pdf_mentions(self, term: str) -> bool:
        from documents.files.text_rows import pdf_page_text

        return self.pdf and any(compact(term) in compact(page) for page in pdf_page_text(self.readable_path()))

    def place(self, sheet: Sheet, row: int, column: int) -> str:
        """Where a summary row is in the original: its page for a PDF (never the converted sheet's name), else sheet and row."""
        if not self.pdf:
            return f"“{sheet.title}”第{row}行"
        region = self.page_region(sheet, row, column)
        return f"第{region[0]}页" if region else "PDF汇总表"

    def pdf_column_marks(self, sheet: Sheet, heading: range, columns: dict[str, int], rows: list[int], aliases: tuple[str, ...]) -> dict[int, EvidenceSource | None] | None:
        """Per summary row, whether the column printed under one of `aliases` is written there, read in the PDF text layer.

        For a column the table conversion did not keep (574 folds 日期, the 备注 header and every remark cell into R9:R23).
        The column spans the vertical rulings around its printed header; each row spans its own name cell. Text inside is
        cited; a picture or a drawn mark inside one row is unread (None); otherwise an observed blank. A picture that
        crosses a row's ruling, such as the company seal over the header and two rows, is no row's remark; a speck under
        1pt both ways carries nothing. None as a whole: no such header is printed above these rows.
        """
        if not self.pdf or not rows:
            return None
        name = columns["name"]
        first = self.page_region(sheet, rows[0], name)
        tops = []
        for r in heading:
            for column in columns.values():
                if sheet.ws.cell(r, column).value not in (None, "") and (region := self.page_region(sheet, r, column)) and region[0] == (first[0] if first else None):
                    tops.append(region[1][1])
        if first is None or not tops:
            return dict.fromkeys(rows)
        page_number, top, bottom = first[0], min(tops), first[1][1]
        wanted = {compact(alias) for alias in aliases}
        with fitz.open(str(self.doc.path)) as document:
            page = document[page_number - 1]
            obscured: list[fitz.Rect] = []
            words = printed_words(page, obscured=obscured)
            heads = [w for w in words if compact(w[4]) in wanted and top <= (w[1] + w[3]) / 2 <= bottom]
            if not heads:
                return None
            if len(heads) != 1:
                return dict.fromkeys(rows)
            x0, y0, x1, y1 = heads[0][:4]
            middle = (y0 + y1) / 2
            rulings = []
            drawings = page.get_drawings()
            for drawing in drawings:
                for item in drawing["items"]:
                    if item[0] == "l" and abs(item[1].x - item[2].x) < 0.5:
                        rulings.append((item[1].x, min(item[1].y, item[2].y), max(item[1].y, item[2].y)))
                    elif item[0] == "re" and item[1].width <= 1.5:
                        rulings.append(((item[1].x0 + item[1].x1) / 2, item[1].y0, item[1].y1))
            crossing = [x for x, low, high in rulings if low <= middle <= high]
            left = max((x for x in crossing if x <= x0), default=None)
            right = min((x for x in crossing if x >= x1), default=None)
            images = [list(image["bbox"]) for image in page.get_image_info()]
        self.facts.reads.record({"kind": "pdf_page", "page": page_number}, heads[0][4])
        if left is None or right is None:
            return dict.fromkeys(rows)
        marks: dict[int, EvidenceSource | None] = {}
        for r in rows:
            region = self.page_region(sheet, r, name)
            if region is None or region[0] != page_number:
                marks[r] = None
                continue
            low, high = region[1][1], region[1][3]
            cell = (left, low, right, high)
            written = " ".join(w[4] for w in words if left < (w[0] + w[2]) / 2 < right and low < (w[1] + w[3]) / 2 < high).strip()
            inside = [
                box
                for box in images
                if (box[2] - box[0] >= 1 or box[3] - box[1] >= 1) and box[0] < right and box[2] > left and box[1] < high and box[3] > low and box[1] >= low - 1 and box[3] <= high + 1
            ]
            drawn = any(_inside(drawing["rect"], cell) for drawing in drawings)
            if any(box.intersects(cell) for box in obscured) or (not written and (inside or drawn)):
                marks[r] = None
            else:
                marks[r] = self.facts.reads.record({"kind": "pdf_region", "page": page_number, "bbox": list(cell), "coordinate_system": "pdf_points_unrotated"}, written)
        return marks

    def unavailable(self, *kinds: str) -> bool:
        return has_unavailable_counterpart(self.batch, kinds, customer="UAES")

    def named(self, place: str) -> str:
        return self.facts.named(place)

    def drawing_page_types(self, item: AuditInput):
        return drawing_pages(item, read_image=self.transcribe, witness=self.facts.reads.record, cache={}, until_drawing=True, located_roles=True)

    @staticmethod
    def is_table(item: AuditInput, *, formats: frozenset[str] = TABLE_FORMATS) -> bool:
        return Path(item.file_url).suffix.lower() in formats

    def drawing_sheet(self) -> Sheet | None:
        """Only the separate drawing layout requires a single visible sheet."""
        return single([sheet for sheet in worksheets(self.scope) if sheet.ws.sheet_state == "visible"])

    def _inventory_sheets(self) -> list[Sheet]:
        """A negative search needs the whole report, including hidden worksheets."""
        if self.pdf or self.scope.workbook is None:
            return []
        sheets = worksheets(self.scope)
        return sheets if len(sheets) == len(self.scope.workbook.sheetnames) else []

    def inventory(self) -> tuple[EvidenceSource, ...]:
        """Locate the worksheet ranges of a completed native report search."""
        ranges = []
        for sheet in self._inventory_sheets():
            rows, columns = sheet_extent(sheet)
            if sheet.ws._images:
                return ()
            area = checked_text_range(self.facts, sheet, 1, 1, rows, columns)
            if area is None:
                return ()
            ranges.append(area)
        return tuple(ranges)

    def study_regions(self) -> dict[str, StudyRegion]:
        """Read the entire sheet natively. One view covers its text, graphics and measured indices."""
        if self.doc.path.suffix.lower() not in {".xlsx", ".xlsm"}:
            return {}
        sheets = self._inventory_sheets()
        tables = self.doc.snapshot["tables"]
        if len(sheets) != len(tables):
            return {}
        columns = {compact(label) for key in ("Cpk", "Ppk", "tCpk", "tPpk", "plan") for label in capability.SUMMARY_FIELDS[key]}
        regions = {}
        for sheet, table in zip(sheets, tables, strict=True):
            rows, cols = sheet_extent(sheet)
            if sheet.title != table["id"] or (rows, cols) != (table["rows"], table["cols"]) or sheet.ws._images:
                return {}
            graphics = drawing_regions(self.doc, sheet.title, rows, cols)
            if graphics is None:
                return {}
            cells = table["cells"]
            if any(compact(c["value"]) in columns for c in cells.values()) or any(term in compact(sheet.title) for term in ("目录", "目次", "contents")):
                return {}
            if any(cell["state"] != "known" for cell in cells.values()):
                return {}
            report = self.statistics_in_sheet(sheet)
            if report is None or not {"Cpk", "Ppk"} <= report.values.keys():
                return {}
            # Only numeric or empty helper columns may fall outside the visual frame.
            labels = {key: cell["value"] for key, cell in cells.items() if isinstance(cell["value"], str) and cell["value"].strip()}
            right = max(
                *(col for _, _, col in report.cells.values()),
                *(coordinate_to_tuple(key)[1] for key in labels),
                *(box[3] for box in graphics),
                *(box[3] for box in table["merges"]),
            )
            statistics = tuple((role, ref(row, col)) for role, (_, row, col) in report.cells.items())
            source = native_range_site(self.doc, sheet.title, 1, 1, rows, cols)
            if not source:
                return {}
            areas = tuple(f"{ref(top, left)}:{ref(bottom, end)}" for top, left, bottom, end in sorted(graphics))
            objects = table.get("visual_evidence", ())
            captions = tuple(text for item in objects for text in item["graphic_labels"]) if all("graphic_labels" in item for item in objects) else None
            regions[sheet.title] = StudyRegion(source, f"A1:{ref(rows, right)}", areas, statistics, "\n".join(labels.values()), captions)
        return regions

    def reports(self, ctx: RuleContext) -> list[Report]:
        if ctx.workbook is None:
            return []
        found = []
        for sheet in Table(ctx).find_sheets("能力报告"):
            if (statistics := self._optional_section(sheet, "能力统计区")) is not None:
                found.append(self.statistics_report(sheet, statistics))
            elif self._optional_section(sheet, "实测数据区") is not None:
                found.extend(self.grid_reports(sheet))
        if self.pdf and found:
            self.pdf_indices(found)
        return found

    @staticmethod
    def _optional_section(sheet: Sheet, name: str):
        try:
            return sheet.section(name)
        except ReadAbort:
            return None

    def statistics_report(self, sheet: Sheet, section) -> Report:
        report = Report(f"“{sheet.title}”")
        labels = {name: {compact(alias) for alias in aliases} for name, aliases in (("读数次数", capability.READINGS), ("Cpk", capability.CPK), ("Ppk", capability.PPK))}
        value_column = section.column("统计值").header_col
        for row in section.rows("统计项", "统计值"):
            label = compact(row.value("统计项"))
            for name, wanted in labels.items():
                if label not in wanted or name in report.values:
                    continue
                observed = row.observation("统计值")
                raw = observed.value
                number = None if observed.state == "unresolved" else metric(raw)
                if number is not None:
                    report.values[name] = number
                    report.cells[name] = (sheet, row.row_index, value_column)
                    report.gaps.pop(name, None)
                elif observed.state == "unresolved":
                    report.errors[name] = Place.of(f"{name}（第{row.row_index}行）为错误值“{raw}”", sheet, row.row_index, value_column)
                elif raw in (None, "") and self.uncomputed(sheet, row.row_index, value_column):
                    report.gaps[name] = Place.of(f"{name}（第{row.row_index}行）是没有计算结果的公式", sheet, row.row_index, value_column)
                else:
                    report.errors[name] = Place.of(f"{name}（第{row.row_index}行）为“{raw if raw is not None else ''}”，不是数值", sheet, row.row_index, value_column)
        for name in labels:
            if name not in report.values and name not in report.errors:
                report.gaps.setdefault(name, f"未找到{name}的统计行")
        return report

    def _pdf_sample_bound(self, sheet: Sheet, header: int, last: int, columns: list[int]) -> tuple[int, EvidenceSource] | None:
        """A missing reading in the conversion cannot lower the upper bound from the printed grid."""
        page_number = None
        bounds = fitz.Rect()
        for row in range(header, last + 1):
            for col in columns:
                # A subgroup heading spanning more than one row is still a heading.
                # Its image must not hide samples below it, or count as a sample.
                merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, col)
                if merged and merged.min_row <= header < row:
                    continue
                region = self.page_region(sheet, row, col)
                if region is None or page_number is not None and region[0] != page_number:
                    return None
                page_number, box = region
                if row > header:
                    bounds |= fitz.Rect(box)
        if page_number is None or bounds.is_empty:
            return None
        with fitz.open(self.doc.path) as pdf:
            page = pdf[page_number - 1]
            page.set_rotation(0)
            if not page.rect.contains(bounds) or any(bounds.intersects(image["bbox"]) for image in page.get_image_info()):
                return None
            obscured: list[fitz.Rect] = []
            tokens = sum(len(_NUMBER.findall(word[4])) for word in printed_words(page, obscured=obscured) if bounds.intersects(word[:4]))
            if not tokens or any(bounds.intersects(box) for box in obscured):
                return None
            return tokens, self.record_page(page_number, "")

    def _samples(self, sheet: Sheet, header: int, left: int, last: int, columns: list[int]) -> SampleCount:
        """A native anchor contributes at most one cell. A PDF conversion can pack several cells together."""
        if not columns or last <= header:
            return SampleCount()
        minimum = maximum = 0
        unread = False
        for row in range(header + 1, last + 1):
            for col in columns:
                merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, col)
                if merged and (merged.min_row, merged.min_col) != (row, col):
                    continue
                cell = sheet.ws.cell(row, col)
                raw = cell.value
                if self.pdf:
                    if UNREADABLE in str(raw):
                        return SampleCount()
                    maximum += len(_NUMBER.findall(str(raw)))
                elif cell.data_type == "e":
                    # A displayed Excel error is known, but is not a reading.
                    self.facts.cite(sheet, row, col)
                    unread = True
                elif raw in (None, ""):
                    if self.uncomputed(sheet, row, col):
                        maximum += 1
                        unread = True
                else:
                    maximum += 1
                    if metric(raw) is not None and not re.search(r"\d\s+\d", str(raw)):
                        minimum += 1
        if self.pdf:
            observed = self._pdf_sample_bound(sheet, header, last, columns)
            if observed is None:
                return SampleCount()
            printed, site = observed
            return SampleCount((site,), 0, max(maximum, printed))
        source = examined_range(self, sheet, header, left, last, max(columns))
        if source is None:
            return SampleCount()
        sites = verifiable_range(self.facts, source) if unread else (source,)
        return SampleCount(sites, minimum, maximum)

    def grid_reports(self, sheet: Sheet) -> list[Report]:
        """Each team/subgroup header starts a new report. Do not join adjacent reports."""
        rows, columns = sheet_extent(sheet)
        team = {compact(alias) for alias in sheet.ctx.resource.columns["组号"].aliases}
        starts = [cell for cell in sheet.scan_non_empty(row_min=1, row_max=rows, col_min=1, col_max=columns) if compact(sheet.ws.cell(cell.row_index, cell.col_index).value) in team]
        reports = []
        for index, anchor in enumerate(starts):
            start, left = anchor.row_index, anchor.col_index
            end = starts[index + 1].row_index - 1 if index + 1 < len(starts) else rows
            subgroups = [
                cell.col_index for cell in sheet.scan_non_empty(row_min=start, row_max=start, col_min=left + 1, col_max=columns) if re.fullmatch(capability.SUBGROUP, str(cell.value()).strip())
            ]
            last = start
            for row in range(start + 1, end + 1):
                merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, left)
                label = "" if merged and merged.min_row != row else str(sheet.cell(row, left).value() or "").strip()
                # Limits and analysis rows after the samples are not readings.
                if label and not compact(label).startswith(capability.SAMPLE_ROW):
                    break
                last = row
            where = Place.of(f"“{sheet.title}”第{start}行起的实测数据", sheet, start, left)
            reports.append(Report(where, grid=self._samples(sheet, start, left, last, subgroups)))
        return reports

    def measured_count(self, report: Report) -> SampleCount | None:
        """Bind an independent measured area only to its own statistics block."""
        if report.grid is not None or not report.cells:
            return report.grid
        sheet, _, _ = next(iter(report.cells.values()))
        count = self._statistics_grid(sheet)
        if self.pdf and count is not None:
            stated = report.cells.get("读数次数")
            region = self.page_region(*stated) if stated else None
            if not region or any(getattr(s.locator, "page", None) != region[0] for s in count.sources):
                return SampleCount(count.sources)
        return count

    def _statistics_grid(self, sheet: Sheet) -> SampleCount | None:
        rows, cols = sheet_extent(sheet)
        # Inspect header candidates without recording unrelated calculations as observed data.
        positions = sheet.ctx.ops.iter_filled_cell_positions(sheet.ws, row_min=1, row_max=rows, col_min=1, col_max=cols)
        labels = {(r, c): str(sheet.ws.cell(r, c).value).strip() for r, c in positions}
        team = {compact(alias) for alias in sheet.ctx.resource.columns["组号"].aliases}
        if any(compact(v) in team for v in labels.values()) and self._optional_section(sheet, "实测数据区") is not None:
            grids = [r.grid for r in self.grid_reports(sheet) if r.grid is not None]
            if len(grids) == 1:
                return grids[0]
            return SampleCount(tuple(s for g in grids for s in g.sources))

        titles = [pos for pos, text in labels.items() if re.match(r"^实测结果(?:$|[\s(（:：])", text)]
        if titles:
            if len(titles) != 1:
                return SampleCount()
            # A merged heading owns only its columns. A neighbouring field can
            # also start on an earlier header row and span down beside this one.
            top, left = titles[0]
            title = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, top, left)
            header = title.max_row if title else top
            band = sheet.ctx.ops.iter_filled_cell_positions(sheet.ws, row_min=top, row_max=header, col_min=left, col_max=cols)
            adjacent = min((c for _, c in band if c > left), default=cols + 1)
            right = title.max_col if title and title.max_col > left else cols
            if adjacent <= right:
                return SampleCount()
            body = [(r, c) for r, c in labels if r > header and c < adjacent]
            if not body or any(not left <= c <= right or metric(labels[r, c]) is None and sheet.ws.cell(r, c).data_type != "e" for r, c in body):
                return SampleCount()
            if len({r for r, _ in body}) != max(r for r, _ in body) - header:
                return SampleCount()
            return self._samples(sheet, header, left, rows, list(range(left, right + 1)))

        # Some studies continue the subgroup numbers across blocks. Count only the intersections
        # of numbered subgroups and numbered samples, not adjacent chart data or averages.
        sizes = [pos for pos, v in labels.items() if compact(v).endswith("numberofreadingspersubgroup")]
        groups = [(r, c) for (r, c), text in labels.items() if compact(text) == "n" and (_text_count(labels.get((r, c + 1))) or _text_count(labels.get((r + 1, c))) == 1)]
        if self.pdf or not sizes or not groups:
            return None
        if len(sizes) != 1:
            return SampleCount()
        r, c = sizes[0]
        merge = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, r, c)
        size = _text_count(labels.get((r, (merge.max_col if merge else c) + 1)))
        next_group = 1
        sources: list[EvidenceSource] = []
        minimum = maximum = 0
        for top, left in sorted(groups):
            columns = []
            for col in range(left + 1, cols + 1):
                number = _text_count(labels.get((top, col)))
                if number is None:
                    break
                if number != next_group:
                    return SampleCount(tuple(sources))
                next_group += 1
                columns.append(col)
            last = top
            while _text_count(labels.get((last + 1, left))) == last + 1 - top:
                last += 1
            if size != last - top:
                return SampleCount(tuple(sources))
            block = self._samples(sheet, top, left, last, columns)
            if block.maximum is None:
                return SampleCount(tuple(sources))
            sources.extend(block.sources)
            minimum += block.minimum
            maximum += block.maximum
        return SampleCount(tuple(sources), minimum, maximum)

    def page_metric(self, report: Report, page: fitz.Page, name: str) -> None:
        """Bind a printed Ppk/Cpk label to its value on the same physical line."""
        page.set_rotation(0)
        obscured: list[fitz.Rect] = []
        words = printed_words(page, sort=True, obscured=obscured)
        prefix = name.casefold() + "="
        candidates = []
        for index, word in enumerate(words):
            if not word[4].casefold().startswith(name.casefold()):
                continue
            token = ""
            for end in words[index : index + 3]:
                if end is not word and (end[0] < word[2] or min(end[3], word[3]) <= max(end[1], word[1])):
                    break
                token += end[4]
                field, sep, number = token.casefold().partition("=")
                if sep and field == name.casefold() and (value := metric(number)) is not None:
                    if not any(mask.intersects(fitz.Rect(word[:4]) | fitz.Rect(end[:4])) for mask in obscured):
                        candidates.append((word, end, value))
                    break
                if not prefix.startswith(token.casefold()):
                    break
        if len(candidates) != 1:
            report.gaps[name] = f"第{page.number + 1}页未能将唯一的{name}标签和值定位到同一行"
            return
        word, end, value = candidates[0]
        report.values[name] = value
        if self.facts.transcribed_page(self.doc.file_version_id, page.number + 1):
            report.originals[name] = self.record_page(page.number + 1, end[4])
        else:
            if word is not end:
                self.facts.reads.record(native_pdf_locator(page, word[:4]), word[4])
            report.originals[name] = self.facts.reads.record(native_pdf_locator(page, end[:4]), end[4])
        report.gaps.pop(name, None)

    def pdf_indices(self, reports: list[Report]) -> None:
        """Read the two indices of the original PDF report pages outside the converted grid."""
        with fitz.open(self.readable_path()) as document:
            pages = [page for page in document if capability.PDF_CPK in (text := printed_text(page)) and capability.PDF_PPK in text]
            if len(pages) != len(reports):
                for report in reports:
                    if report.grid is not None:
                        for name in ("Cpk", "Ppk"):
                            report.gaps[name] = f"PDF文字层的报告页数（{len(pages)}）与读出的实测数据表数（{len(reports)}）不一致，{name}不能对应到报告"
                return
            for report, page in zip(reports, pages):
                report.where = f"第{page.number + 1}页"
                for name in ("Cpk", "Ppk"):
                    self.page_metric(report, page, name)

    def read_reports(self, ctx: RuleContext) -> list[Report]:
        reports = self.reports(ctx) if self.pdf else [report for _, report in self.native_studies(ctx)]
        if not reports:
            if self.unreadable_pdf():
                raise unable("PDF原件有未读出表格或没有文字层的页面，检查程序未能定位工艺能力认证报告，需人工复核。")
            raise unable("检查程序未能在原件中定位工艺能力认证报告（未找到 DESCRIPTIVE STATISTICS/VALUES 统计表或 team/No.1 实测数据表），需人工复核。")
        return reports

    def statistics_in_sheet(self, sheet):
        labels = {"label": {"descriptivestatistics", "統計値descriptivestatistics"}, "value": {"values"}}
        found = header(sheet, labels, ("label", "value"))
        if not found:
            return None
        start, cols = found
        report = Report(f"“{sheet.title}”")
        metrics = {
            "Cpk": {compact(v) for v in capability.CPK} | {"cpk"},
            "Ppk": {compact(v) for v in capability.PPK} | {"ppk"},
            "读数次数": {compact(v) for v in capability.READINGS},
        }
        possible = False
        fields = {name: [] for name in metrics}
        for r in range(start + 1, sheet.ws.max_row + 1):
            label = compact(sheet.ws.cell(r, cols["label"]).value)
            for name, aliases in metrics.items():
                if label in aliases:
                    fields[name].append(sheet.ws.cell(r, cols["value"]))
            possible |= ("ppk" in label or label in {"performanceindex", "过程性能指数", "工程性能指数"}) and label not in metrics["Ppk"]
        for name, cells in fields.items():
            if len(cells) != 1:
                report.gaps[name] = f"{name}统计行{'重复' if cells else '缺失'}"
                continue
            cell = cells[0]
            if (number := metric(cell.value)) is not None:
                report.values[name] = number
                report.cells[name] = (sheet, cell.row, cell.column)
            elif cell.data_type == "e":
                report.errors[name] = Place.of(f"{name}为错误值“{cell.value}”", sheet, cell.row, cell.column)
            elif compact(cell.value) in _EMPTY and self.uncomputed(sheet, cell.row, cell.column):
                report.gaps[name] = f"{name}是没有计算结果的公式"
            elif cell.value is not None and str(cell.value).strip():
                report.errors[name] = Place.of(f"{name}为“{cell.value}”，不是数值", sheet, cell.row, cell.column)
            elif name != "Ppk":
                report.errors[name] = Place.of(f"{name}的实测值为空白", sheet, cell.row, cell.column)
        ppk = fields["Ppk"]
        explicit_blank = len(ppk) == 1 and ppk[0].value in (None, "") and "Ppk" not in report.gaps
        report.only_cpk = "Cpk" in report.values and not possible and (not ppk or explicit_blank)
        if report.only_cpk:
            cell = fields["Cpk"][0]
            self.cite(sheet, cell.row, cell.column)
            # The role deciding the negative search was read to the bottom of this statistics region.
            report.ppk_scope = self.facts.cite(sheet, start, cols["label"])
        return report

    def native_studies(self, ctx):
        if ctx.workbook is None:
            return
        titles = {compact(title) for title in capability.STUDY_TITLES}
        for sheet in worksheets(ctx):
            try:
                report = self.statistics_in_sheet(sheet)
            except ReadAbort as stop:
                if not stop.unread:
                    raise
                yield sheet, Report(f"“{sheet.title}”", gaps=dict.fromkeys(("Cpk", "Ppk", "读数次数"), stop.message))
                continue
            if report is not None:
                yield sheet, report
                continue
            if self._optional_section(sheet, "实测数据区") is not None and (grids := self.grid_reports(sheet)):
                for report in grids:
                    yield sheet, report
                continue
            headings = [cell for _, row in sheet.written_rows() for cell in row if compact(cell.value) in titles]
            if headings or any(title in compact(sheet.title) for title in titles):
                report = Report(f"“{sheet.title}”")
                aliases = capability.MEASURED_FIELDS
                values = {role: [] for role in aliases.values()}
                # A different layout may be a title followed by consecutive printed
                # label/value lines. Don't pick numbers out of limits, notes or a second block.
                if len(headings) == 1:
                    heading = headings[0]
                    for r in range(heading.row + 1, sheet.ws.max_row + 1):
                        cell = sheet.ws.cell(r, heading.column)
                        fields = re.split(r"[:：=]", str(cell.value), maxsplit=1)
                        if (role := aliases.get(compact(fields[0]))) is None:
                            break
                        merged = ctx.ops.get_detailed_merge_info(sheet.ws, cell.row, cell.column)
                        source = cell if len(fields) == 2 else sheet.ws.cell(cell.row, (merged.max_col if merged else cell.column) + 1)
                        values[role].append((source, metric(fields[1] if len(fields) == 2 else source.value)))
                for role, xs in values.items():
                    if len(xs) != 1:
                        report.gaps[role] = "未能唯一定位本研究的实测值"
                        continue
                    src, number = xs[0]
                    if number is not None:
                        report.values[role] = number
                        report.cells[role] = (sheet, src.row, src.column)
                    elif self.uncomputed(sheet, src.row, src.column):
                        report.gaps[role] = f"{role}是没有计算结果的公式"
                    else:
                        report.errors[role] = Place.of(f"{role}未给出有效数值", sheet, src.row, src.column)
                yield sheet, report

    def indexed_reports(self, ctx):
        if not self.pdf:
            return self.read_reports(ctx)
        found = self.read_reports(ctx)
        # Read each independently identified grid page, not summary values: the
        # original reader only joins pages whose text contains *both* index labels.
        if not all(r.grid is not None for r in found):
            return found
        with fitz.open(self.readable_path()) as source:
            grid = []
            for page in source:
                obscured: list[fitz.Rect] = []
                text = printed_text(page, obscured=obscured)
                if re.search(r"\bteam\b", text, re.I) and re.search(r"\bno\.\s*1\b", text, re.I) and re.search(r"\bsample\s*1\b", text, re.I):
                    grid.append((page, text, bool(obscured)))
            if len(grid) != len(found):
                return found
            for report, (page, text, covered) in zip(found, grid):
                number = page.number + 1
                if report.where == f"第{number}页" and "Ppk" in report.originals:
                    continue
                report.where = f"第{number}页"
                report.values.pop("Ppk", None)
                report.originals.pop("Ppk", None)
                self.page_metric(report, page, "Ppk")
                # A transcription or a page with pictures cannot prove the field is absent.
                if "Ppk" not in report.values and not covered and not page.get_image_info() and not self.facts.transcribed_page(self.doc.file_version_id, number):
                    if re.search(r"(?im)^\s*cpk\s*=\s*[-+]?\d", text) and not re.search(r"\bppk\b|performance\s+index", text, re.I):
                        report.only_cpk = True
                        report.ppk_scope = self.record_page(number, next(line.strip() for line in text.splitlines() if re.match(r"^\s*cpk\s*=", line, re.I)))
        return found

    @staticmethod
    def beside(sheet, label) -> tuple[Any, Any]:
        """(cell right of the label's merge, the field's value cell or None).

        The value is the first written cell to the right on the same row: V040 leaves column D blank between
        "部品番号 Part No." (C8) and F01R20V040 (E8:G8). Reading stops at the next printed field label, so a blank
        field is never filled from its neighbour.
        """
        ws = sheet.ws
        merged = sheet.ctx.ops.get_detailed_merge_info(ws, label.row, label.column)
        column = (merged.max_col if merged else label.column) + 1
        adjacent = ws.cell(label.row, column)
        while column <= ws.max_column:
            cell = ws.cell(label.row, column)
            span = sheet.ctx.ops.get_detailed_merge_info(ws, label.row, column)
            if span and (span.min_row, span.min_col) != (label.row, column):
                return adjacent, None  # a cell merged down from the row above is not this field's value
            if cell.value is not None and (not isinstance(cell.value, str) or cell.value.strip()):
                text = str(cell.value).strip()
                return adjacent, None if compact(text) in _FIELD_LABELS or text.endswith((":", "：")) else cell
            column = (span.max_col if span else column) + 1
        return adjacent, None

    def identities(self, sheet, labels, *, full_sheet=False, unresolved: list[str] | None = None, operands: dict[str, EvidenceSource] | None = None):
        wanted = {compact(v) for v in labels}
        values = set()
        rows = (cells for _, cells in sheet.written_rows()) if full_sheet else sheet.ws.iter_rows(max_row=min(sheet.ws.max_row, 24), max_col=min(sheet.ws.max_column, 80))
        for row in rows:
            for c in row:
                label = compact(c.value)
                if label not in wanted:
                    continue
                adjacent, observed = self.beside(sheet, c)
                if unresolved is not None and (observed is None or observed.data_type == "e" or compact(observed.value) in _EMPTY):
                    where = adjacent if observed is None else observed
                    unresolved.append(f"“{sheet.title}”{where.coordinate}的特性名称未读出")
                    self.cite(sheet, where.row, where.column)
                elif observed is not None and compact(observed.value) not in _EMPTY:
                    self.cite(sheet, observed.row, observed.column)
                    tokens = labelled_number(observed.value) if label in _NUMBER_LABELS else {str(observed.value).strip()}
                    values.update(tokens)
                    if operands is not None and len(tokens) == 1 and not self.pdf:
                        operands[next(iter(tokens))] = self.facts.cite(sheet, observed.row, observed.column)
        return values

    def labelled(self, sheet, labels) -> bool:
        """Whether the top of the sheet prints one of `labels` as a field label, filled or not."""
        wanted = {compact(v) for v in labels}
        return any(compact(c.value) in wanted for row in sheet.ws.iter_rows(max_row=min(sheet.ws.max_row, 24), max_col=min(sheet.ws.max_column, 80)) for c in row)

    def identity(self, sheet, labels):
        values = self.identities(sheet, labels)
        return single(tuple(values))

    def directory_sheets(self, ctx) -> list[Sheet]:
        # A printed directory title can be the only title-bearing element.
        # Resolve both title carriers without interpreting a summary's mere column similarity as a directory.
        title_words = {compact(title) for title in ctx.resource.sheets["能力目录"].include_keywords}

        def is_directory(sheet: Sheet) -> bool:
            ws = sheet.ws
            if compact(ws.title) in title_words:
                return True
            rows, columns = sheet_extent(sheet)
            # Only recognised titles select a sheet. A failed measurement belongs to its own field.
            positions = sheet.ctx.ops.iter_filled_cell_positions(ws, row_min=1, row_max=rows, col_min=1, col_max=columns)
            return any(compact(ws.cell(row, col).value) in title_words for row, col in positions)

        return [sheet for sheet in worksheets(ctx) if is_directory(sheet)] if ctx.workbook is not None else []

    def characteristic_rows(self, sheet: Sheet, header: int, name: int, *, stop: int | None = None) -> tuple[range, Callable[[int, int], bool]]:
        """Read through the last possible name, including drawings beyond the stored grid."""
        doc, _ = self.facts.originals[self.scope.version_for_worksheet(sheet.ws)]
        native = doc.path.suffix.lower() in TABLE_FORMATS
        regions = self.sheet_drawings(sheet) if native else set()
        last = max((bottom for _, left, bottom, right in regions or () if left <= name <= right), default=0)

        def unread(row: int, column: int) -> bool:
            return native and (self.drawn(sheet, row, column) is not False or (sheet.ws.cell(row, column).value is None and self.uncomputed(sheet, row, column)))

        end = max(sheet.ws.max_row, last) + 1
        return range(header + 1, min(stop, end) if stop else end), unread

    def directory_scope(self, ctx) -> tuple[EvidenceSource, ...]:
        """Bind the checked native directory column and each observed entry, never an absent row."""
        dirs = self.directory_sheets(ctx)
        if len(dirs) != 1 or not (header := declared_header(dirs[0], DIRECTORY_SECTION, "name")):
            return ()
        sheet = dirs[0]
        version = self.scope.version_for_worksheet(sheet.ws)
        source_doc, _layout = self.facts.originals[version]
        if source_doc.path.suffix.lower() not in TABLE_FORMATS:
            return ()
        row, columns = header
        column = columns["name"]
        rows, unread = self.characteristic_rows(sheet, row, column)
        try:
            refs = [self.facts.cite(sheet, row, column)]
            for index in rows:
                cell = sheet.ws.cell(index, column)
                if cell.data_type == "e" or unread(index, column):
                    self.cite(sheet, index, column)
                    return ()
                if compact(cell.value) not in _EMPTY | _NAME:
                    refs.append(self.facts.cite(sheet, index, column))
            return tuple(refs) if len(refs) > 1 else ()
        except ReadAbort as stop:
            if not stop.unread:
                raise
            return ()

    def directory(self, ctx):
        dirs = self.directory_sheets(ctx)
        if not dirs:
            return None
        if len(dirs) != 1:
            raise unable("单份过程能力报告有多个目录，无法唯一确定各页范围。")
        sheet = dirs[0]
        h = declared_header(sheet, DIRECTORY_SECTION, "name")
        if not h:
            raise unable(f"目录“{sheet.title}”无可唯一定位的特性名称列。")
        start, cols = h
        process_col = cols.get("process")
        if not process_col:
            # A second-tier “过程” heading belongs to the directory, not to PGQP1.
            hits = [c.column for c in sheet.ws[start + 1] if compact(c.value) == "过程"]
            process_col = hits[0] if len(hits) == 1 else None
        rows = {}
        for r in range(start + 1, sheet.ws.max_row + 1):
            nc = sheet.ws.cell(r, cols["name"])
            name = compact(nc.value)
            if name in _EMPTY or name in _NAME:
                continue
            flag = compact(sheet.ws.cell(r, process_col).value) if process_col else ""
            qualitative = any(compact(sheet.ws.cell(r, cols[k]).value) in _QUAL for k in ("nature", "spec") if k in cols)
            self.cite(sheet, nc.row, nc.column)
            rows.setdefault(name, []).append((nc.coordinate, flag, qualitative))
        if not rows:
            raise unable("目录中的特性行没有读出，不能按空集通过。")
        return self.identity(sheet, _PART), self.identity(sheet, _SET), rows

    def report_studies(self, ctx: RuleContext, *, inventory_gaps: dict[str | None, list[str]] | None = None) -> dict[str, list[tuple[Sheet, Report]]]:
        """Read study sheets; when requested, keep gaps scoped by possible name (None means unknown)."""
        studies: dict[str, list[tuple[Sheet, Report]]] = {}
        identified_sheets = {sheet.title for sheet in self.directory_sheets(ctx)} if inventory_gaps is not None else set()
        for sheet, report in self.native_studies(ctx):
            identified_sheets.add(sheet.title)
            unread_names: list[str] | None = [] if inventory_gaps is not None else None
            names = {compact(name) for name in self.identities(sheet, ("特性名称", "Description", "尺寸编号"), full_sheet=True, unresolved=unread_names)}
            if unread_names and inventory_gaps is not None:
                # An unread label does not erase other names actually printed on the same study.
                for candidate in (None, *sorted(names)):
                    inventory_gaps.setdefault(candidate, []).extend(unread_names)
                continue
            if len(names) > 1:
                reason = f"“{sheet.title}”含有多个研究特性，尚未将每个实测指数对应到具体特性。"
                if inventory_gaps is None:
                    raise unable(reason)
                for candidate in sorted(names):
                    inventory_gaps.setdefault(candidate, []).append(reason)
                continue
            # The sheet name can identify a study only when the study itself
            # does not name its characteristic. One page is not two studies.
            name = next(iter(names), compact(sheet.title))
            if not names and inventory_gaps is not None:
                inventory_gaps.setdefault(None, []).append(f"“{sheet.title}”未明确标注研究特性")
            studies.setdefault(name, []).append((sheet, report))
        if inventory_gaps is not None:
            for ws in ctx.workbook.worksheets:
                if ws.title not in identified_sheets:
                    inventory_gaps.setdefault(None, []).append(f"“{ws.title}”的研究页类型未核实")
        return studies

    def declared_units(self, sheet, end):
        """Only a named dimension-unit field in the introductory metadata, not subsequent attachments."""
        units = []
        labels = {compact(label) for label in capability.DIMENSION_UNIT_FIELDS}
        for index, row in sheet.written_rows():
            if index > end:
                break
            for cell in row:
                label, _, inline = unicodedata.normalize("NFKC", str(cell.value)).partition(":")
                if compact(label) not in labels:
                    continue
                merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, cell.row, cell.column)
                source = cell if inline.strip() else sheet.ws.cell(cell.row, (merged.max_col if merged else cell.column) + 1)
                units.append(TextAt(inline.strip() or source.value, self.facts.cite(sheet.ws, source.row, source.column)))
                self.cite(sheet, cell.row, cell.column)
        return tuple(units)

    def research_components(self, sheet: Sheet):
        # Only component/combined fields explicitly attached to this study; never derive nominal from limits.
        components: list[LocatedComponents] = [{}, {}, {}]
        unread = []
        first_stats = next((cell.row for _, row in sheet.written_rows() for cell in row if compact(cell.value) in {"descriptivestatistics", "統計値descriptivestatistics"}), sheet.ws.max_row + 1)
        sheet_units = self.declared_units(sheet, first_stats - 1) if first_stats > 1 else ()
        combined = {compact(label) for label in capability.COMBINED_SPEC_FIELDS}
        for cell in (c for _, row in sheet.written_rows() for c in row):
            heading, unit = split_unit_header(str(cell.value))
            label = compact(heading)
            combo = label in combined
            position = next((i for i, aliases in enumerate(_TOL) if label in aliases), None)
            if not combo and position is None:
                continue
            merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, cell.row, cell.column)
            value = sheet.ws.cell(cell.row, (merged.max_col if merged else cell.column) + 1)
            units = sheet_units + ((TextAt(unit, self.facts.cite(sheet.ws, cell.row, cell.column)),) if unit else ())
            spec = parse_spec(TextAt(value.value, self.facts.cite(sheet.ws, value.row, value.column)), units=units, diameter=combo or position == 0).value
            if combo and spec and spec.components() is not None:
                for seen, operand in zip(components, spec.operands):
                    seen.setdefault(operand.key(), operand_sources(operand))
            elif position is not None and spec and spec.form == "scalar":
                dimension, amount = spec.operands[0].key()
                components[position].setdefault((dimension, -amount if label == "minus" else amount), operand_sources(spec.operands[0]))
            elif compact(value.value) or self.uncomputed(sheet, value.row, value.column):
                unread.append(f"{sheet.title}!{value.coordinate}（{cell.value}）")
            else:
                continue
            self.cite(sheet, cell.row, cell.column)
        return components, unread


read_report_tables = read_tables(ReportTableReads, RESOURCE, REPORT_LAYOUTS, MATCH_SHEETS)


def counted_fields(ctx):
    """Read each reported planned count from its own labelled field."""
    if ctx.workbook is None:
        return
    wanted = {compact(label) for label in _PLANNED}
    for sheet in Table(ctx).find_sheets("能力报告"):
        plans = {}
        last_column = sheet.ws.max_column
        for _, cells in sheet.written_rows():
            for cell in cells:
                if compact(cell.value) not in wanted:
                    continue
                merged = ctx.ops.get_detailed_merge_info(sheet.ws, cell.row, cell.column)
                column = (merged.max_col if merged else cell.column) + 1
                if column <= last_column:
                    adjacent = sheet.ws.cell(cell.row, column)
                    if (raw := _text_count(adjacent.value)) is not None:
                        plans.setdefault(raw, adjacent)
        yield sheet, plans


def summary_cell(sheet: Sheet, row: int, columns: dict[str, int], field: str, body: range, records: list[int] | None = None):
    """Return the physical anchor, or None if the field cannot be attributed to this row."""
    column = columns[field]
    span = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, column)
    if not span:
        return sheet.ws.cell(row, column)
    if span.min_row not in body or span.max_row not in body:
        return None
    anchor = sheet.ws.cell(span.min_row, span.min_col)
    if any(span.min_col <= col <= span.max_col and col != column for col in columns.values()):
        return None
    # A name or scalar target can span several records in its own column.
    # A shared measurement or plan need not describe each independent result.
    if records and span.min_row < span.max_row and field not in {"name", "tCpk", "tPpk"} and anchor.value is not None:
        if any(span.min_row <= other <= span.max_row and other != row for other in records):
            return None
    return anchor


def _plan_heading(read: ReportTableReads, sheet: Sheet, before: int) -> bool:
    """Bind the plan inside its E12 original. A title can survive a renamed worksheet."""
    doc, _ = read.facts.originals[read.scope.version_for_worksheet(sheet.ws)]
    if doc.path.suffix.lower() in TABLE_FORMATS and compact(sheet.title) == "pgqp1":
        return True
    for r, cells in sheet.written_rows():
        if r >= before:
            break
        if len(cells) == 1 and compact(cells[0].value) in {"pgqp1", "采购件质量计划(pgqp1)"}:
            read.cite(sheet, r, cells[0].column)
            return True
    return False


def target_table_rows(read: ReportTableReads, sheet: Sheet):
    """Keep targets hidden by graphics or uncached formulas distinct from absent targets."""
    metrics = ("tCpk", "tPpk")
    tables = list(summary_headers(sheet, metrics))
    if not tables:
        return
    identified = _plan_heading(read, sheet, tables[0][0].rows.start)
    for band, stop in tables:
        cols = band.columns(sheet)
        rows, unread = read.characteristic_rows(sheet, band.rows[-1], cols["name"], stop=stop)
        for key in metrics:
            if key not in cols:
                continue
            for r in rows:
                cell = summary_cell(sheet, r, cols, key, rows)
                if cell is not None and compact(cell.value) in _EMPTY and not unread(cell.row, cell.column):
                    continue
                label = summary_cell(sheet, r, cols, "name", rows)
                if label is None or label.data_type == "e" or compact(label.value) in _EMPTY:
                    raise unable(f"“{sheet.title}”第{r}行目标值对应的特性未能核实。")
                wanted = metric(cell.value, target=True) if identified and cell is not None else None
                yield compact(label.value), key, sheet.ws.cell(r, cols[key]), wanted


def read_named_parameters(sheet, aliases, *, stop, pattern):
    """Read complete matched parameter names in populated description rows, keeping cell locations."""
    h = header(sheet, aliases, ("operation", "description"))
    certain = {}
    if h:
        start, cols = h
        for r in range(start + 1, sheet.ws.max_row + 1):
            if any(compact(c.value).startswith(stop) for c in sheet.ws[r][:3]):
                break
            cell = sheet.ws.cell(r, cols["description"])
            if not sheet.ws.cell(r, cols["operation"]).value or not isinstance(cell.value, str):
                continue
            for clause in re.split(r"[，,；;]", unicodedata.normalize("NFKC", cell.value)):
                explicit = re.fullmatch(pattern, clause, re.I)
                if explicit:
                    certain[compact(explicit[1])] = (cell.coordinate, False)
    return certain


def column_rows(sheet, header_row, columns, *, stop=()):
    """Yield named original cells until any explicit section delimiter."""
    for r in range(header_row + 1, sheet.ws.max_row + 1):
        if stop and any(compact(c.value).startswith(stop) for c in sheet.ws[r][:3]):
            break
        yield {key: sheet.ws.cell(r, col) for key, col in columns.items()}
