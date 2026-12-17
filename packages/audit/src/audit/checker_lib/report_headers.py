"""Shared roles for capacity, issue and test reports. Customers select the sheet and blank policy."""

import re
from functools import partial
from typing import Any, Literal

import fitz
from documents.contracts.physical import PdfCellRegions
from documents.files.printed import printed_text
from openpyxl.worksheet.worksheet import Worksheet

from audit.contracts import EvidenceSource
from audit.kinds import PpapDocumentType
from audit.models import PdfPage
from audit.proofs import CellSearch, FormFields, HistoryDate, NonEmptyExpect, ReadScope, WrittenValue
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.carrier_proofs import CarrierWorkbook, CellValues, open_carrier_workbook
from audit.tools.compare import compact
from audit.tools.layout_extractors import WorksheetFacts
from audit.tools.row_fields import header_rows
from audit.tools.scan_transcription import same_text

TEST_REPORT = partial(open_carrier_workbook, doc_type=PpapDocumentType.DPVR)
NUMBER_LABELS = ("试验报告编号", "检测报告编号", "报告编号", "文件编号", "编号", "Report No", "Report No.", "Report Number")
REPORT_NUMBER = WrittenValue(NUMBER_LABELS, ("/", "NA"))
SAMPLE_QUANTITY = WrittenValue(
    ("样品数量", "样本数量", "样品数", "样本数", "测试样品数量", "试验样本描述", "数量", "Sample quantity"), ("/", "NA"), ("详见", "参见", "说明", "备注", "附件", "附页", "同上")
)
CAPACITY_FIELDS = ("零件名称", "零件号", "供应商名称", "供应商编码", "产能评估总体结论")


def required(customer: str, fields: tuple[str, ...], blanks: tuple[str, ...] = ()) -> FormFields:
    return FormFields(customer, dict.fromkeys(fields, NonEmptyExpect(blank_tokens=blanks)))


def absent_header(carrier: CarrierWorkbook, roles: tuple[str, ...], scope: ReadScope | None = None) -> dict[str, RawFact[Any]]:
    # When every worksheet is excluded, the search witness is the workbook itself.
    if scope is None or (not scope.total and not scope.searched_sources):
        scope = ReadScope(total=1, checked=1, searched_sources=(carrier.file_scope(),))
    return dict.fromkeys(roles, MissingSlot(scope))


FIXTURE_REPORT = partial(open_carrier_workbook, doc_type=PpapDocumentType.CHECKING_FIXTURE_APPROVAL_REPORT)


FIXTURE_REPORT_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("零件号", ("零件号",)),
    ("零件名", ("零件名",)),
    ("G.D&T图号", ("g.d&t图号",)),
    ("产品图纸更改级别", ("产品图纸更改级别",)),
    ("总成号", ("总成号",)),
    ("年型", ("年型",)),
    ("设计方", ("设计方",)),
    ("制造方", ("制造方",)),
    ("检具号", ("检具号",)),
    ("三坐标检测机构", ("三坐标检测机构",)),
)


def _margin_title(carrier: CarrierWorkbook, page: int, regions: PdfCellRegions, sheet: int) -> str:
    """A printed title can sit above the top border, outside the converted grid."""
    if not page or carrier.scans.page(page):
        return ""
    with fitz.open(carrier.doc.path) as pdf:
        original = pdf[page - 1]
        top = min((fitz.Rect(box) * original.rotation_matrix).y0 for number, box in regions[sheet].values() if number == page)
        above = fitz.Rect(0, 0, original.rect.width, top) * original.derotation_matrix
        return compact(printed_text(original, above))


def fixture_header_sheets(
    carrier: CarrierWorkbook,
    part: Literal["检具清单", "检具认可报告"],
    fields: tuple[str, ...],
    *,
    rows: int,
    cols: int,
) -> list[Worksheet]:
    """Bind one printed form at a time. A converted worksheet name may belong to a preceding page."""
    assert carrier.workbook is not None
    pdf = carrier.conversion_artifact
    found = []
    for index, sheet in enumerate(carrier.workbook):
        if carrier.source_format != "pdf" and "指南" in sheet.title:
            continue
        regions = pdf.cell_regions.get(index, {}) if pdf else {}
        pages: dict[int, dict[tuple[int, int], str]] = {}
        for row in sheet.iter_rows(max_row=min(sheet.max_row, rows), max_col=min(sheet.max_column, cols)):
            for cell in row:
                if cell.value is None:
                    continue
                if regions and cell.coordinate not in regions:
                    continue
                page = regions[cell.coordinate][0] if regions else 0
                pages.setdefault(page, {})[cell.row, cell.column] = compact(cell.value)
        for page, cells in pages.items():
            if pdf and "指南" in pdf.page_sections.get(page, ""):
                continue
            guides = {r for (r, _), text in cells.items() if "指南" in text}
            if any(r in guides and part in text for (r, _), text in cells.items()):
                continue
            if part == "检具清单":
                if not any(header_rows(cells, {field: (field,) for field in fields}, require=fields)):
                    continue
            else:
                missing = {field for field in fields if not any(field in text for text in cells.values())}
                if missing:
                    if missing != {part} or not pdf:
                        continue
                    title = _margin_title(carrier, page, pdf.cell_regions, index)
                    if part not in title or "指南" in title:
                        continue
            found.append(sheet)
            break
    return found


def fixture_title(customer: str) -> CellSearch:
    return CellSearch(customer, "检具清单标题", "“项目检具清单”前须紧接车型代号（1至5个英文字母加1至4位数字）", re.compile(r"[A-Za-z]{1,5}[0-9]{1,4}项目检具清单"))


def _scanned_title(carrier: CarrierWorkbook, area: EvidenceSource) -> Read[str] | None:
    """A form reference and a title can trade reading order inside one printed cell."""
    sources = carrier.located_sources((area,))
    if len(sources) != 1 or not isinstance(sources[0].locator, PdfPage):
        return None
    page = carrier.scans.page(sources[0].locator.page)
    if not page or len(page.pair.grids) != 1:
        return None

    def title(rows) -> tuple[int, int, str, str] | None:
        found = []
        for r, row in enumerate(rows):
            for c, value in enumerate(row[:12]):
                text = "".join((value or "").split())
                # Keep the entire adjacent alphanumeric code. Only the rule
                # decides whether the number of letters and digits is valid.
                for match in re.finditer(r"(?:[a-zA-Z]+[0-9]+)?项目检具清单", text):
                    found.append((r, c, match.group(), text[: match.start()] + text[match.end() :]))
        return found[0] if len(found) == 1 else None

    a, b = ((table.columns, *table.rows[:11]) for reading in page.readings for table in reading.tables)
    left, right = title(a), title(b)
    if left is None or left != right:
        return None
    row, col, text, _ = left
    if same_text(a[row][col], b[row][col]):
        return None  # The unread slot was elsewhere. It cannot be closed by this title.
    return Read(text, sources[0].model_copy(update={"excerpt": text}))


def fixture_titles(carrier: CarrierWorkbook, sheets: tuple[Worksheet, ...], *, prefix_at_left: bool) -> CellValues:
    if len(sheets) != 1:
        return CellValues(carrier.select_sheets()[1], ())
    grid = WorksheetFacts(sheets[0], carrier.file_version_id, carrier.uncomputed)
    height, width = min(grid.max_row, 12), min(grid.max_col, 12)
    area = grid.region(1, 1, height, width)
    cells: list[Read[str] | Unread] = []
    for row in range(1, height + 1):
        for col in range(1, width + 1):
            if grid.anchor(row, col) != (row, col) or not grid.is_filled(row, col):
                continue
            fact = grid.read(row, col)
            if isinstance(fact, Unread):
                cells.append(fact)
                continue
            text = "".join(str(fact.raw).split())
            if "项目检具清单" not in text:
                continue
            cells.append(Read(text, fact.source))
            adjacent = col - 1 if prefix_at_left else grid.bounds(row, col)[3] + 1
            if 1 <= adjacent <= width and grid.is_filled(row, adjacent):
                other = grid.read(row, adjacent)
                if isinstance(other, Unread):
                    cells.append(other)
                else:
                    value = "".join(str(other.raw).split())
                    if prefix_at_left:
                        cells.append(Read(value + text, fact.source, other.source))
                    else:
                        cells.append(Read(text + value, other.source, fact.source))
            break
        else:
            continue
        break
    if not prefix_at_left and carrier.scans.transcribed and len(cells) == 1 and isinstance(cells[0], Unread):
        if title := _scanned_title(carrier, area):
            return CellValues(ReadScope(total=1, checked=1, searched_sources=(title.source,)), (title,))
    return CellValues(ReadScope(total=1, checked=1, searched_sources=(area,)), tuple(cells))


def revision_dates(customer: str, *, blanks: tuple[str, ...] = ()) -> FormFields:
    return FormFields(customer, {"PFMEA开始日期": HistoryDate("first", blanks), "PFMEA修订日期": HistoryDate("last", blanks)})
