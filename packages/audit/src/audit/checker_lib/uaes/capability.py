"""Physical observations from capability reports and related tables."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import fitz

from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.materials import drawing_pages
from audit.checker_lib.uaes.resources import capability, combine, pgqp1
from audit.checker_lib.uaes.resources.capability import _NAME, _TOL, DIRECTORY_SECTION, DRAWING, EXACT_COLUMNS
from audit.checker_lib.uaes.table_read import TableRead, read_tables
from audit.checker_lib.uaes.tables import sheet_extent
from audit.checker_lib.uaes.visual import transcribe_field
from audit.contracts import AuditInput
from audit.engine.rule_engine import Decision, GuardStop, RuleContext, Sheet, Table
from audit.engine.rule_engine.context import unable
from audit.tools.batch import has_unavailable_counterpart
from audit.tools.compare import compact
from audit.tools.quantity_ir import QuantityKey, TextAt, parse_spec
from audit.tools.records import single
from audit.tools.row_fields import header_roles, split_unit_header

_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


@dataclass
class Report:
    """One capability certification report: each index read as a number, or why it could not be."""

    where: str
    values: dict[str, Decimal] = field(default_factory=dict)
    gaps: dict[str, str] = field(default_factory=dict)
    # Indices the original itself shows as a formula error (#DIV/0!): the original is illegible there.
    errors: dict[str, str] = field(default_factory=dict)
    # The readings count is an upper bound: every number in the measured-results area.
    bounded: bool = False
    only_cpk: bool = False
    cells: dict[str, tuple[Sheet, int, int]] = field(default_factory=dict)


def _number(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        result = Decimal(str(value))
        return result if result.is_finite() else None
    text = "".join(str(value).split()).lstrip(">＞≥=")
    try:
        result = Decimal(text)
        return result if result.is_finite() else None
    except InvalidOperation:
        return None


def _placed(text: str, *places: str) -> str:
    """`text` remembering the cell of the first of `places` that remembers one."""
    cell = next((place.cell for place in places if isinstance(place, Place) and place.cell is not None), None)
    return text if cell is None else Place.of(text, *cell)


_PGQP1 = "E12"


_EMPTY = {"", "/", "-", "—", "na", "n/a", "无"}


# A stated planned sample count, printed adjacent to its own label.
_PLANNED = ("规定样本数", "规定样本量", "计划样本数", "计划样本量", "plannedsamplesize", "requiredsamplesize")


_DRAWING = ("图纸", "drawing")


def _text_count(raw: Any) -> Decimal | None:
    if isinstance(raw, bool) or not re.fullmatch(r"\d+(?:\.0+)?", str(raw).strip()):
        return None
    return Decimal(str(raw).strip())


# These are document labels, not inferred classifications of a filename or an operation.
# "部品番号 Part No." is the Japanese/English form of 零件号 (product owner, 2026-12-04).

_PART = ("零件号码", "零件号", "Part No/零件号:", "Part number", "部品番号 Part No.")


_SET = ("报告组号", "报告套号", "总报告编号", "报告套件编号", "report set id", "master report number")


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


def header(sheet, aliases, required, *, limits=(2000, 256)):
    """A single unambiguous row of declared field labels; never borrow labels from another row."""
    rows, cols = sheet.ws.max_row, sheet.ws.max_column
    if rows > limits[0] or cols > limits[1]:
        raise unable(f"“{sheet.title}”的范围过大，不能确认已读全。")
    cells = {(cell.row, cell.column): cell.value for row in sheet.ws.iter_rows(max_row=rows, max_col=cols) for cell in row if isinstance(cell.value, str)}
    for index, hit_columns in header_roles(cells, aliases, exact=aliases):
        found: dict[str, list[int]] = {}
        for column, roles in hit_columns.items():
            for role in roles:
                found.setdefault(role, []).append(column)
        if all(key in found for key in required):
            if any(len(matches) > 1 for matches in found.values()):
                raise unable(f"“{sheet.title}”第{index}行重复列名，不能唯一定位。")
            return index, {key: col[0] for key, col in found.items()}
    return None


def declared_header(sheet: Sheet, section: str, *required: str):
    """Project the existing resource vocabulary while retaining duplicate physical positions."""
    resource = sheet.ctx.resource
    spec = resource.sections[section]
    lead = f"{section}:"
    aliases = {name.removeprefix(lead): column.aliases for name, column in resource.columns.items() if column.section_name == section and name.startswith(lead)}
    return header(sheet, aliases, required, limits=(spec.header_search_max_row, spec.header_search_max_col))


def metric(value, *, target=False):
    text = compact(value)
    if target:
        text = text.removeprefix("≥").removeprefix(">=")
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

    def pdf_mentions(self, term: str) -> bool:
        from documents.files.text_rows import pdf_page_text

        return self.pdf and any(compact(term) in compact(page) for page in pdf_page_text(str(self.doc.path)))

    def unavailable(self, *kinds: str) -> bool:
        return has_unavailable_counterpart(self.batch, kinds, customer="UAES")

    def inventory(self) -> None:
        self.scope.record_execution()

    def named(self, place: str) -> str:
        return self.facts.named(place)

    def drawing_page_types(self, item: AuditInput):
        return drawing_pages(item, read_image=self.transcribe, witness=self.facts.reads.record, cache={}, until_drawing=True)

    @staticmethod
    def is_table(item: AuditInput, *, formats: frozenset[str] = TABLE_FORMATS) -> bool:
        return Path(item.file_url).suffix.lower() in formats

    def sheets(self, ctx=None):
        ctx = self.scope if ctx is None else ctx
        if ctx.workbook is None:
            return []
        return [Sheet(ctx, ws) for ws in ctx.workbook.worksheets if ws.sheet_state == "visible"]

    def reports(self, ctx: RuleContext) -> list[Report]:
        if ctx.workbook is None:
            return []
        found = []
        for sheet in Table(ctx).find_sheets("能力报告", on_missing=Decision.IGNORE):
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
        except GuardStop:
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
                number = None if observed.state == "unresolved" else _number(raw)
                if number is not None:
                    report.values[name] = number
                    report.gaps.pop(name, None)
                elif observed.state == "unresolved":
                    report.errors[name] = Place.of(f"{name}（第{row.row_index}行）为错误值“{raw}”", sheet, row.row_index, value_column)
                elif raw in (None, "") and self.uncomputed(sheet, row.row_index, value_column):
                    report.gaps[name] = Place.of(f"{name}（第{row.row_index}行）是没有计算结果的公式", sheet, row.row_index, value_column)
                else:
                    report.gaps[name] = Place.of(f"{name}（第{row.row_index}行）为“{raw if raw is not None else ''}”，不是数值", sheet, row.row_index, value_column)
        for name in labels:
            if name not in report.values and name not in report.errors:
                report.gaps.setdefault(name, f"未找到{name}的统计行")
        return report

    def grid_reports(self, sheet: Sheet) -> list[Report]:
        """When adjacent report blocks share a sheet, each team/subgroup header starts a new report."""
        rows, columns = sheet_extent(sheet)
        team = {compact(alias) for alias in sheet.ctx.resource.columns["组号"].aliases}
        starts = [cell.row_index for cell in sheet.scan_non_empty(row_min=1, row_max=rows, col_min=1, col_max=columns) if compact(cell.value()) in team]
        reports = []
        for index, start in enumerate(starts):
            end = starts[index + 1] - 1 if index + 1 < len(starts) else rows
            subgroups = [cell.col_index for cell in sheet.scan_non_empty(row_min=start, row_max=start, col_min=1, col_max=columns) if re.fullmatch(capability.SUBGROUP, str(cell.value()).strip())]
            label_column = next(cell.col_index for cell in sheet.scan_non_empty(row_min=start, row_max=start, col_min=1, col_max=columns) if compact(cell.value()) in team)
            count = 0
            for row in range(start + 1, end + 1):
                merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, label_column)
                label = "" if merged and merged.min_row != row else str(sheet.cell(row, label_column).value() or "").strip()
                # The control-limit and analysis rows after the samples are not readings.
                if label and not compact(label).startswith(capability.SAMPLE_ROW):
                    break
                for column in subgroups:
                    merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, column)
                    if merged and (merged.min_row, merged.min_col) != (row, column):
                        continue
                    count += len(_NUMBER.findall(str(sheet.cell(row, column).value() or "")))
            report = Report(Place.of(f"“{sheet.title}”第{start}行起的实测数据", sheet, start, label_column), bounded=True)
            if count:
                report.values["读数次数"] = Decimal(count)
            else:
                # No number read is a reading gap, never a count of zero.
                report.gaps["读数次数"] = Place.of(f"“{sheet.title}”第{start}行起的实测数据区未读出任何数值", sheet, start, label_column)
            reports.append(report)
        return reports

    def pdf_indices(self, reports: list[Report]) -> None:
        """Cpk and Ppk of PDF report pages, which state them outside the ruled table (the text layer)."""
        import fitz

        pages = []
        with fitz.open(str(self.doc.path)) as document:
            for page in document:
                text = page.get_text()
                if capability.PDF_CPK in text and capability.PDF_PPK in text:
                    pages.append((page.number + 1, text))
        for report in reports:
            if not report.bounded:
                continue
            for name in ("Cpk", "Ppk"):
                report.gaps[name] = f"PDF文字层的报告页数（{len(pages)}）与读出的实测数据表数（{len(reports)}）不一致，{name}不能对应到报告"
        if len(pages) != len(reports):
            return
        for report, (number, text) in zip(reports, pages):
            report.where = f"第{number}页"
            for name, label in (("Cpk", capability.PDF_CPK), ("Ppk", capability.PDF_PPK)):
                values = re.findall(re.escape(label) + r"\s*(-?\d+(?:\.\d+)?)", text)
                if len(values) == 1:
                    report.values[name] = Decimal(values[0])
                    self.facts.reads.record({"kind": "pdf_page", "page": number}, f"{label} {values[0]}")
                    report.gaps.pop(name, None)
                else:
                    report.gaps[name] = f"第{number}页文字层中“{label}”后有{len(values)}个数值"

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
            elif compact(cell.value) not in _EMPTY:
                report.gaps[name] = f"{name}“{cell.value}”不是数值"
        ppk = fields["Ppk"]
        explicit_blank = len(ppk) == 1 and compact(ppk[0].value) in _EMPTY and "Ppk" not in report.gaps
        report.only_cpk = "Cpk" in report.values and not possible and (not ppk or explicit_blank)
        if report.only_cpk:
            cell = fields["Cpk"][0]
            self.cite(sheet, cell.row, cell.column)
        return report

    def native_studies(self, ctx):
        titles = {compact(title) for title in capability.STUDY_TITLES}
        for sheet in self.sheets(ctx):
            try:
                report = self.statistics_in_sheet(sheet)
            except GuardStop as stop:
                if stop.decision != Decision.UNABLE:
                    raise
                yield sheet, Report(f"“{sheet.title}”", gaps=dict.fromkeys(("Cpk", "Ppk", "读数次数"), stop.message))
                continue
            if report is not None:
                yield sheet, report
                continue
            if self._optional_section(sheet, "实测数据区") is not None:
                for report in self.grid_reports(sheet):
                    yield sheet, report
                continue
            headings = [cell for row in sheet.ws.iter_rows() for cell in row if compact(cell.value) in titles]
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
                    if len(xs) == 1 and xs[0][1] is not None:
                        src, number = xs[0]
                        report.values[role] = number
                        report.cells[role] = (sheet, src.row, src.column)
                    else:
                        report.gaps[role] = "未能唯一定位本研究的实测值"
                yield sheet, report

    def indexed_reports(self, ctx):
        if not self.pdf:
            return self.read_reports(ctx)
        found = self.read_reports(ctx)
        # Read each independently identified grid page, not summary values: the
        # original reader only joins pages whose text contains *both* index labels.
        if not all(r.bounded for r in found):
            return found
        with fitz.open(str(self.doc.path)) as source:
            pages = [(p.number + 1, p.get_text(), bool(p.get_image_info())) for p in source]
        grid = [(n, t, images) for n, t, images in pages if re.search(r"\bteam\b", t, re.I) and re.search(r"\bno\.\s*1\b", t, re.I) and re.search(r"\bsample\s*1\b", t, re.I)]
        if len(grid) != len(found):
            return found
        for report, (n, t, images) in zip(found, grid):
            report.where = f"第{n}页"
            values = re.findall(r"(?im)^\s*ppk\s*=\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+))(?=\s|$)", t)
            report.values.pop("Ppk", None)
            if len(values) == 1:
                report.values["Ppk"] = Decimal(values[0])
                self.facts.reads.record({"kind": "pdf_page", "page": n}, f"Ppk={values[0]}")
            elif not images and re.search(r"(?im)^\s*cpk\s*=\s*[-+]?\d", t) and not re.search(r"\bppk\b|performance\s+index", t, re.I):
                report.only_cpk = True
                self.facts.reads.record({"kind": "pdf_page", "page": n}, next(line.strip() for line in t.splitlines() if re.match(r"^\s*cpk\s*=", line, re.I)))
            else:
                report.gaps["Ppk"] = f"第{n}页Ppk测得值未能唯一读取"
        return found

    def identities(self, sheet, labels, *, full_sheet=False, unresolved: list[str] | None = None):
        wanted = {compact(v) for v in labels}
        values = set()
        rows = sheet.ws.iter_rows() if full_sheet else sheet.ws.iter_rows(max_row=min(sheet.ws.max_row, 24), max_col=min(sheet.ws.max_column, 80))
        for row in rows:
            for c in row:
                if compact(c.value) not in wanted:
                    continue
                merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, c.row, c.column)
                end = merged.max_col if merged else c.column
                observed = sheet.ws.cell(c.row, end + 1)
                if unresolved is not None and (observed.data_type == "e" or compact(observed.value) in _EMPTY):
                    unresolved.append(f"“{sheet.title}”{observed.coordinate}的特性名称未读出")
                    self.cite(sheet, observed.row, observed.column)
                elif observed.value is not None and compact(observed.value) not in _EMPTY:
                    values.add(str(observed.value).strip())
                    self.cite(sheet, observed.row, observed.column)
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
        dirs = []
        for ws in ctx.workbook.worksheets:
            if ws.sheet_state != "visible":
                continue

            def is_contents(v):
                return compact(v) in title_words

            if is_contents(ws.title) or any(is_contents(c.value) for row in ws.iter_rows(max_row=min(4, ws.max_row), max_col=min(ws.max_column, 20)) for c in row):
                dirs.append(Sheet(ctx, ws))
        return dirs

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
        for row in sheet.ws.iter_rows(max_row=end):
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
        components: list[set[QuantityKey]] = [set(), set(), set()]
        unread = []
        first_stats = next((cell.row for row in sheet.ws.iter_rows() for cell in row if compact(cell.value) in {"descriptivestatistics", "統計値descriptivestatistics"}), sheet.ws.max_row + 1)
        sheet_units = self.declared_units(sheet, first_stats - 1) if first_stats > 1 else ()
        combined = {compact(label) for label in capability.COMBINED_SPEC_FIELDS}
        for cell in (c for row in sheet.ws.iter_rows() for c in row):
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
                for seen, key in zip(components, spec.components()):
                    seen.add(key)
            elif position is not None and spec and spec.form == "scalar":
                dimension, amount = spec.operands[0].key()
                components[position].add((dimension, -amount if label == "minus" else amount))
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
    for sheet in Table(ctx).find_sheets("能力报告", on_missing=Decision.IGNORE):
        rows, columns = sheet_extent(sheet)
        plans = {}
        for cells in sheet.ws.iter_rows(min_row=1, max_row=rows, max_col=columns):
            for i, cell in enumerate(cells):
                if compact(cell.value) not in wanted:
                    continue
                merged = ctx.ops.get_detailed_merge_info(sheet.ws, cell.row, cell.column)
                j = merged.max_col if merged else i + 1
                if j < len(cells) and (raw := _text_count(cells[j].value)) is not None:
                    plans.setdefault(raw, cells[j])
        yield sheet, plans


def target_table_rows(read: TableRead, sheet, section, metrics):
    """Yield authored index targets, including formulas whose values were not cached."""
    for key in metrics:
        table = declared_header(sheet, section, "name", key)
        if table:
            start, cols = table
            for r in range(start + 1, sheet.ws.max_row + 1):
                name = compact(sheet.ws.cell(r, cols["name"]).value)
                cell = sheet.ws.cell(r, cols[key])
                if name and (compact(cell.value) not in _EMPTY or (cell.value is None and read.uncomputed(sheet, r, cell.column))):
                    yield name, key, cell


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
