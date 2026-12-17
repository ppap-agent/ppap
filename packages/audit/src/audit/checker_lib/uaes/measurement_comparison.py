"""Read the two sample headers and their original measurement cells in each comparison table."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from documents.original import Original, snapshot
from documents.read_limits import ParserLimitError
from documents.table.address import ref
from documents.table.reader import EvidenceBudget, EvidenceLimitError, TableReader
from openpyxl.utils.cell import coordinate_to_tuple

from audit.checker_lib.uaes.resources.measurement_comparison import FORM_NUMBER
from audit.contracts import EvidenceSource
from audit.evidence import cell_locator, read_cell
from audit.models import ExcelCell, ExcelRange, PdfPage
from audit.tools.audit_ir import Read, Unread
from audit.tools.compare import compact
from audit.tools.read import blank, decimal_value, evidence_source, located_text
from audit.tools.scan_transcription import TRANSCRIBED, readable_pdf

_HEADERS = {
    "serial": ("序号", "pos.id", "posid", "序号pos.id"),
    "feature": ("特性描述", "特性值", "尺寸", "特性", "characteristicdescription", "characteristicvalue", "特性描述characteristicdescription", "特性值characteristicvalue"),
    "upper": ("公差上限", "上公差", "uppertolerance", "公差上限uppertolerance"),
    "lower": ("公差下限", "下公差", "lowertolerance", "公差下限lowertolerance"),
    "width": ("公差带", "公差带宽度", "tolerancerange", "tolerancewidth", "公差带tolerancerange"),
    "UAES": ("uaes", "联电", "uaes实测值", "uaes测量值", "顾客实测值", "顾客实测值customer"),
    "供应商": ("供应商", "supplier", "供应商实测值", "供应商测量值", "供应商实测值supplier"),
}
_ALIASES = {alias: name for name, aliases in _HEADERS.items() for alias in aliases}
_SIDES = ("UAES", "供应商")


@dataclass(frozen=True)
class SampleColumn:
    side: str
    piece: Read | Unread
    column: int


@dataclass(frozen=True)
class ComparisonRow:
    number: int
    serial: str
    features: tuple[EvidenceSource, ...]
    tolerances: dict[str, Read | Unread]
    readings: tuple[Read | Unread, ...]
    feature_key: tuple[str, ...] = ()


@dataclass(frozen=True)
class ComparisonTable:
    name: str
    header: tuple[EvidenceSource, ...]
    roles: frozenset[str]
    form_labels: tuple[EvidenceSource, ...]
    difference_labels: tuple[EvidenceSource, ...]
    columns: tuple[SampleColumn, ...]
    rows: tuple[ComparisonRow, ...]
    partial: bool
    section: int = 0


def reading_sources(fields: tuple[Read | Unread, ...]) -> tuple[EvidenceSource, ...]:
    """Cite contiguous numeric cells together. A range still carries the original values in order."""
    groups: list[list[EvidenceSource]] = []
    previous = None
    for field in fields:
        if not isinstance(field, Read) or blank(field.raw):
            continue
        source = field.source
        position = coordinate_to_tuple(source.locator.cell) if isinstance(source.locator, ExcelCell) else None
        if not position or not previous or position != (previous[0], previous[1] + 1):
            groups.append([])
        groups[-1].append(source)
        previous = position
    result = []
    for group in groups:
        start, end = group[0].locator, group[-1].locator
        excerpt = " ".join(source.excerpt for source in group)
        if len(group) > 1 and len(excerpt) <= 500 and isinstance(start, ExcelCell) and isinstance(end, ExcelCell):
            locator = ExcelRange(sheet=start.sheet, start=start.cell, end=end.cell)
            result.append(evidence_source(group[0].file_version_id, locator, excerpt))
        else:
            result.extend(group)
    return tuple(result)


def _label(value: object) -> str:
    text = compact(value)
    if text.startswith(("双方测量差异", "differenceinpercentageoftolerance")):
        return "difference"
    return _ALIASES.get(text, _ALIASES.get(compact(str(value).partition("\n")[0]), ""))


def _comparison_form(value: object) -> bool:
    # A reference in an instruction sentence does not establish a separate comparison form.
    return any(re.match(rf"^(?:(?:测量比较报告|测量对比报告|measurementcomparisonreport|表号|表单编号)[:(\-]*)?f[-_]?pu[-_]?{FORM_NUMBER}(?!\d)", compact(line)) for line in str(value).splitlines())


def _tables(doc: Original, table: dict[str, Any], transcribed: bool, partial: bool, form_labels: tuple[EvidenceSource, ...]):
    suffix, name = doc.path.suffix.lower(), table["id"]
    reader = TableReader(table, EvidenceBudget())
    page = table.get("page")
    place = f"第{page}页" if page else name

    def cell(row: int, column: int, *, sample: bool = False) -> Read | Unread:
        item = read_cell(table, row, column, reader=reader)
        if item["state"] != "known" or (sample and (item.get("merge") or item["anchor"] != ref(row, column))):
            return Unread("单元格未读清或跨件合并")
        raw = item.get("value")
        if transcribed and page is not None:
            if blank(raw):
                return Unread("扫描转录未确认该格为空")
            source = evidence_source(doc.file_version_id, PdfPage(page=page), f"{TRANSCRIBED}{raw}", visual=True)
        else:
            source = evidence_source(doc.file_version_id, cell_locator(suffix, name, row, column), raw)
        return Read(raw, source)

    # Sparse original rows only. Expand merged header spans, never fill measurement cells by adjacency.
    occupied: dict[int, list[str]] = defaultdict(list)
    for address, fact in table["cells"].items():
        if blank(fact.get("value")) and fact["state"] == "known":
            continue
        occupied[coordinate_to_tuple(address)[0]].append(str(fact.get("value")))
    headers = []
    explicit = any(_comparison_form(label.excerpt) for label in form_labels)
    for row, values in sorted(occupied.items()):
        names = {_label(value) for value in values}
        # A known comparison form must remain in scope when the side headings are unreadable.
        candidate = explicit and names.intersection({"serial", "feature"}) and names.intersection({"width", "upper", "lower"})
        if not candidate and not names.intersection((*_SIDES, "difference")):
            continue
        labels = {}
        for column in range(1, table["cols"] + 1):
            field = cell(row, column)
            if isinstance(field, Read) and (label := _label(field.raw)):
                labels[column] = (label, field.source)
        kinds = {label for label, _ in labels.values()}
        if candidate or "difference" in kinds or (kinds.intersection(_SIDES) and kinds.difference(_SIDES)):
            headers.append((row, labels))

    section = 0
    for index, (row, labels) in enumerate(headers):
        current_section = section
        stop = headers[index + 1][0] if index + 1 < len(headers) else table["rows"] + 1
        columns = []
        if row + 1 < stop:
            for column in range(1, table["cols"] + 1):
                piece = cell(row + 1, column, sample=True)
                if column in labels:
                    side = labels[column][0]
                    if side not in _SIDES:
                        continue
                elif isinstance(piece, Read) and decimal_value(piece.raw) is not None:
                    side = "测量方不明"
                else:
                    continue
                columns.append(SampleColumn(side, piece, column))
        sources = tuple(dict.fromkeys([source for _, source in labels.values()] + [col.piece.source for col in columns if isinstance(col.piece, Read)]))
        rows = []
        for number, values in sorted(occupied.items()):
            if not row + 1 < number < stop:
                continue
            if any(compact(value).startswith(("结论", "conclusion", "uaes技术中心", "uaes测量部门", "可以接受", "☑可以接受", "测量比较报告")) or _comparison_form(value) for value in values):
                section = number
                break
            fields = [(role, cell(number, col)) for col, (role, _) in labels.items() if role not in (*_SIDES, "difference")]
            serial = next((compact(f.raw) for role, f in fields if role == "serial" and isinstance(f, Read)), "")
            if serial in {"i.e.", "ie", "例", "示例", "example"}:
                continue
            readings = tuple(cell(number, col.column, sample=True) for col in columns)
            # Blank template rows have a preprinted serial, cached width and calculated percentage only.
            has_readings = any(isinstance(f, Unread) or not blank(f.raw) for f in readings)
            has_feature = any(role in {"feature", "upper", "lower"} and isinstance(f, Read) and not blank(f.raw) for role, f in fields)
            has_width = any(role == "width" and isinstance(f, Read) and decimal_value(f.raw) not in (None, 0) for role, f in fields)
            if not (has_readings or has_feature or (serial and has_width)):
                continue
            features = tuple(f.source for role, f in fields if role in {"serial", "feature"} and isinstance(f, Read) and not blank(f.raw))
            limits = {role: f for role, f in fields if role in {"upper", "lower", "width"}}
            key = tuple(compact(f.raw) if isinstance(f, Read) else "" for role, f in fields if role == "feature")
            rows.append(ComparisonRow(number, re.sub(r"^(\d+)\.0$", r"\1", serial), features, limits, readings, key))
        roles = frozenset(role for role, _ in labels.values())
        differences = tuple(source for role, source in labels.values() if role == "difference")
        yield ComparisonTable(place, sources, roles, form_labels, differences, tuple(columns), tuple(rows), partial, current_section)


def comparison_tables(doc: Original) -> tuple[ComparisonTable | Unread, ...]:
    path, manifest = readable_pdf(doc.path, version=doc.file_version_id)
    try:
        data = doc.snapshot if Path(path) == doc.path else snapshot(path)
    except ParserLimitError:
        return (Unread("原件超出表格读取范围，无法确认逐件对标区"),)
    results: list[ComparisonTable | Unread] = [Unread(f"第{page.page}页未读清，无法确认逐件对标范围") for page in manifest.failed]
    form_labels: dict[str | int, list[EvidenceSource]] = defaultdict(list)
    for value, location in located_text(data):
        text = compact(value)
        if re.search(r"f[-_]?pu[-_]?\d+|(?:模板|表单|表格|表式|template)(?:版本|版次|version|rev)|测量比较报告v\d", text) or re.fullmatch(r"v\d+(?:\.\d+)?", text):
            key = location.get("sheet") or location.get("page") or "word"
            if location.get("page") not in manifest.pages:
                form_labels[key].append(evidence_source(doc.file_version_id, location, value))
    covered: set[str | int] = set()
    for table in data["tables"]:
        page = table.get("page")
        key = page or ("word" if doc.path.suffix.lower() == ".docx" else table["id"])
        try:
            for block in _tables(doc, table, page in manifest.pages, page in manifest.partial_pages, tuple(form_labels[key])):
                results.append(block)
                covered.add(key)
        except EvidenceLimitError:
            results.append(Unread("表格超出读取范围，无法确认逐件对标区"))
            covered.add(key)
    for key, labels in form_labels.items():
        if key not in covered and any(_comparison_form(label.excerpt) for label in labels):
            place = f"第{key}页" if isinstance(key, int) else key
            results.append(ComparisonTable(place, tuple(labels), frozenset(), tuple(labels), (), (), (), True))
            covered.add(key)
    for page in data.get("pages", []):
        if page["page"] not in covered and ("双方测量差异" in compact(page["text"]) or _comparison_form(page["text"])):
            results.append(Unread(f"第{page['page']}页逐件测量对比区未能还原，请核对原件"))
    return tuple(results)
