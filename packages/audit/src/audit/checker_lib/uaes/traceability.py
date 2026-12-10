"""Evaluate the five physical areas of the UAES component traceability form."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

from documents.original import Original
from documents.read_limits import ReadLimits
from documents.table.address import ref
from documents.table.reader import visual_region
from openpyxl.utils.cell import coordinate_to_tuple

from audit.checker_lib.uaes.diagnostic_sites import native_range_site
from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.resources.traceability import (
    TRACEABILITY_TITLE,
    UNFILLED_MARKS,
)
from audit.checker_lib.uaes.tables import PLACEHOLDERS
from audit.checker_lib.uaes.visual import read_visual_fields
from audit.clauses import Verdict
from audit.contracts import AuditInput, EvidenceSource
from audit.evidence import cell_locator
from audit.pdf_tables import prepare_pdf_workbook
from audit.tools.audit_diagnostics import visual_witnesses
from audit.tools.compare import compact
from audit.tools.label_binding import bind_label
from audit.tools.read import FormText

NUMBERING = re.compile(r"^[\(（]?\d+[\.．、\)）]?")


def placeholder(text: str) -> bool:
    """A cell that writes only a placeholder word or unfilled marks."""
    own = compact(text)
    return own in PLACEHOLDERS or (bool(own) and all(char in UNFILLED_MARKS for char in own))


def observe_marks(
    item: AuditInput, reads: OriginalReads, *, anywhere: dict[str, str], local: dict[str, str], fields: tuple[tuple[str, str, str], ...]
) -> tuple[list[str], list[str], Verdict | None, dict[str, tuple[EvidenceSource, ...]]]:
    """First establish a mark anywhere, then check whether it belongs to the supplier."""
    whole, failure = read_visual_fields(item, anywhere, existential_fields=tuple(anywhere), native=False)
    reads.include(whole.sources)
    if failure:
        return [], [], failure, {}
    absent = [name for name, key, _ in fields if whole.sources and whole.state(key) == "absent"]
    sources = {name: visual_witnesses(whole.sources, key, False) for name, key, _ in fields if name in absent}
    unknown: list[str] = []
    if len(absent) < len(fields):
        block, failure = read_visual_fields(item, local, existential_fields=tuple(local), native=False)
        reads.include(block.sources)
        if failure and not absent:
            return [], [], failure, {}
        for name, _, key in fields:
            observed = block.state(key) if block.sources and not failure else "unknown"
            if name in absent and observed == "present":
                absent.remove(name)
                unknown.append(name + "（整件与签署区的观察冲突）")
            elif name not in absent:
                if observed == "absent":
                    absent.append(name)
                    sources[name] = visual_witnesses(block.sources, key, False)
                elif observed != "present":
                    unknown.append(name)
    return absent, unknown, failure, sources


_FOOTER = re.compile(r"(?:供应商)?(?:签署|签字|盖章|编制|审核|批准)(?:人|栏|处)?")


def _title(text: str) -> bool:
    return any(compact(line) in {TRACEABILITY_TITLE, TRACEABILITY_TITLE + "表"} for line in text.splitlines())


def _substance(value: str, header_labels: set[str], hints: tuple[str, ...]) -> bool:
    if value in header_labels or re.fullmatch(r"追溯(?:信息|内容)?说明", value):
        return False
    rest = value
    for label in sorted(map(compact, hints), key=len, reverse=True):
        rest = rest.replace(label, "")
    letters = re.sub(r"[\W_]+", "", rest)
    return bool(letters and (rest == value or not letters.isdigit()))


@dataclass
class AreaFindings:
    missing: list[str] = field(default_factory=list)
    # Areas whose heading was not recognised: their content was not inspected, so they are not proved empty.
    untitled: list[str] = field(default_factory=list)
    holes: list[str] = field(default_factory=list)
    placeholders: list[str] = field(default_factory=list)
    unread: list[str] = field(default_factory=list)
    # Keys are the findings themselves; the subject, original witnesses and what the supplier sees there are assigned together.
    witnesses: dict[str, tuple[str, tuple[EvidenceSource, ...], str]] = field(default_factory=dict)


class TraceTable:
    """Physical table anchors including merged extents, uncertainty and drawing coverage."""

    def __init__(self, data: dict[str, Any], fmt: str, *, areas: dict[str, tuple[str, ...]], prepared: bool):
        self.areas_spec = areas
        self.headers = {compact(label) for labels in areas.values() for label in labels}
        self.prepared = prepared
        self.data = data
        self.format = fmt
        self.name = data["id"]
        self.headings: list[tuple[int, int, str]] = []
        self.titles: list[tuple[int, int]] = []
        self.cells: dict[tuple[int, int], tuple[str, str]] = {}
        self.spans = {(r, c): (r, c, rr, cc) for r, c, rr, cc in data["merges"]}
        for address, fact in data["cells"].items():
            point = row, col = coordinate_to_tuple(address)
            anchor = fact.get("anchor", address)
            if anchor != address:
                # Word repeats the anchor of each cell covered by a merge.
                ar, ac = coordinate_to_tuple(anchor)
                _, _, rr, cc = self.spans.get((ar, ac), (ar, ac, ar, ac))
                self.spans[ar, ac] = ar, ac, max(rr, row), max(cc, col)
                continue
            raw = "" if fact.get("value") is None else str(fact["value"])
            state = fact["state"]
            if not raw.strip() and state == "known":
                continue
            self.cells[point] = raw, state
            if state != "known":
                continue
            if _title(raw):
                self.titles.append(point)
            if (area := NUMBERING.sub("", compact(raw))) in self.areas_spec:
                self.headings.append((row, col, area))
        first_section = min((r for r, _, _ in self.headings), default=data["rows"])
        self.titles = [point for point in self.titles if point[0] <= first_section]

    def location(self, row: int, col: int) -> dict | None:
        if self.prepared:
            source = self.data["cells"].get(ref(row, col), {}).get("source", {})
            if not all(source.get(k) for k in ("page", "row", "column", "bbox")):
                return None
            return {"kind": "pdf_cell", **{k: source[k] for k in ("page", "row", "column", "bbox")}}
        loc = cell_locator(self.format, self.name, row, col).model_dump(mode="json")
        bbox = self.data["cells"].get(ref(row, col), {}).get("source", {}).get("bbox")
        if bbox:
            loc["bbox"] = bbox
        return loc

    def cell(self, reads: OriginalReads, point: tuple[int, int]) -> tuple[EvidenceSource, ...]:
        if location := self.location(*point):
            return (reads.record(location, self.cells.get(point, ("", "known"))[0]),)
        return ()

    def region(self, reads: OriginalReads, top: int, left: int, bottom: int, right: int) -> tuple[EvidenceSource, ...]:
        if self.prepared or not (0 < top <= bottom and 0 < left <= right):
            return ()
        if source := native_range_site(reads.doc, self.name, top, left, bottom, right):
            reads.include((source,))
            return (source,)
        # Word has cell locations, not spreadsheet ranges. Cite both extents of the already-inspected native region.
        if self.format == ".docx":
            corners = tuple(dict.fromkeys(((top, left), (bottom, right))))
            return tuple(s for cell in corners for s in self.cell(reads, cell))
        return ()

    def place(self, point: tuple[int, int]) -> str:
        loc = self.location(*point)
        if loc and loc["kind"] == "pdf_cell":
            return f"第{loc['page']}页第{loc['row']}行第{loc['column']}列"
        if loc and loc["kind"] == "docx_cell":
            return f"表{loc['table']}第{loc['row']}行第{loc['column']}列"
        return f"{self.name} {ref(*point)}"

    def areas(self, reads: OriginalReads) -> AreaFindings:
        result = AreaFindings()
        present = {name for _, _, name in self.headings}
        for area in self.areas_spec:
            if area in present:
                continue
            # Retain the inspected scope for negative evidence; a sheet can have only its title.
            description = f"“{area}”（表中未见标题为该名称的区域）"
            result.untitled.append(description)
            result.witnesses[description] = (area, self.region(reads, 1, 1, self.data["rows"], self.data["cols"]), f"表中未见标题为“{area}”的区域")
        ordered = sorted(self.headings)
        for i, (row, col, area) in enumerate(ordered):
            self.cell(reads, (row, col))
            end = ordered[i + 1][0] - 1 if i + 1 < len(ordered) else self.data["rows"]
            self._inspect_area(area, row, col, end, result, reads)
        return result

    def _inspect_area(self, area: str, start: int, col: int, end: int, result: AreaFindings, reads: OriginalReads) -> None:
        cells = [(p, v, state) for p, (v, state) in self.cells.items() if start <= p[0] <= end and p != (start, col)]
        end = min((p[0] - 1 for p, v, state in cells if state == "known" and _FOOTER.fullmatch(compact(v))), default=end)
        data, labels, placeholders, unknown = [], [], [], []
        for point, raw, state in cells:
            if point[0] > end:
                continue
            value = compact(raw)
            # Bind an inline value only to its own printed tag; apply exactly the same
            # placeholder and numeric-value rules whether written with or without its tag.
            binding = bind_label(raw, self.areas_spec[area])
            if binding is not None and binding.inline is not None:
                value = compact(binding.inline)
            if state in {"known", "unknown_excel_error"} and placeholder(value):
                placeholders.append(point)
                description = f"“{area}”{self.place(point)}填“{raw}”"
                result.witnesses[description] = (area, self.cell(reads, point), f"“{area}”{self.place(point)}只填了“{raw}”")
                result.placeholders.append(description)
            elif state != "known":
                unknown.append(point)
                self.cell(reads, point)
            elif not _title(raw) and _substance(value, self.headers, self.areas_spec[area]):
                data.append(point)
                self.cell(reads, point)
            else:
                labels.append(point)
        drawings = [visual_region(shape) for shape in self.data.get("visual_evidence", [])]
        obscured = any(box is None or box[0] <= end and box[2] >= start for box in drawings)
        bounds = f"“{area}”（起点 {self.place((start, col))}）"
        if not data:
            if unknown or obscured or self.format == ".xls":
                result.unread.append(bounds + "未取得可确认的实质内容")
            else:
                description = bounds + "未读到实质内容"
                result.missing.append(description)
                result.witnesses[description] = (area, self.region(reads, start, 1, end, self.data["cols"]), f"“{area}”中未读到实质内容")
            return
        if unknown:
            result.unread.append(bounds + "有未能读取的单元格")
        first = min(r for r, _ in data)
        grid = len({c for r, c in labels if r < first}) > 1
        occupied: list[set[int]] = [set(), set()]
        covered: list[set[int]] = [set(), set()]
        for points, is_data in ((data, True), (labels, False)):
            for r, c in points:
                r1, c1, r2, c2 = self.spans.get((r, c), (r, c, r, c))
                for axis, span in enumerate((range(max(r1, start), min(r2, end) + 1), range(c1, c2 + 1))):
                    if is_data:
                        occupied[axis].update(span)
                    if is_data or not grid:
                        covered[axis].update(span)
        # A placeholder is a separate defect. Its row or column is occupied, even
        # though it cannot supply either endpoint of the substantive data interval.
        for point in placeholders:
            r, c = point
            r1, c1, r2, c2 = self.spans.get(point, (r, c, r, c))
            covered[0].update(range(r1, r2 + 1))
            covered[1].update(range(c1, c2 + 1))
        for axis, name in enumerate(("行", "列")):
            for index in range(min(occupied[axis]) + 1, max(occupied[axis])):
                if index in covered[axis]:
                    continue
                point = (index, min(occupied[1])) if axis == 0 else (first, index)
                self.cell(reads, point)
                detail = f"“{area}”{self.place(point)}"
                hidden = any(p[axis] == index for p in unknown) or any(box is None or box[axis] <= index <= box[axis + 2] and box[0] <= end and box[2] >= start for box in drawings)
                if hidden or self.format == ".xls":
                    result.unread.append(detail + "可能有未读取内容")
                else:
                    description = detail + "整" + name + "没有实质内容"
                    result.holes.append(description)
                    cell_extent = (index, min(occupied[1]), index, max(occupied[1])) if axis == 0 else (min(occupied[0]), index, max(occupied[0]), index)
                    result.witnesses[description] = (area, self.region(reads, *cell_extent), f"“{area}”已有内容之间有一整{name}没有实质内容")


@dataclass(frozen=True)
class LocateIssue:
    state: Literal["absent", "unknown", "error"]
    reason: str


def read_regions(doc: Original, form: FormText, reads: OriginalReads, *, areas: dict[str, tuple[str, ...]]) -> AreaFindings | LocateIssue:
    data = doc.snapshot
    fmt = data["source"]["format"]
    if fmt == ".pdf" and len(data["tables"]) > 1 and not data["coverage"]["unresolved_pages"]:
        try:
            data = prepare_pdf_workbook(str(doc.path), data, ReadLimits())
        except (OSError, ValueError, RuntimeError):
            return LocateIssue("error", "无法读取跨页追溯表，尚未取得该表的区域结论。")
    prepared = data.get("prepared_format") == "xlsx"
    tables = [TraceTable(t, fmt, areas=areas, prepared=prepared) for t in data["tables"]]
    outside = [(value, loc) for value, loc in form.entries if loc["kind"] in {"docx_paragraph", "pdf_block"} and _title(value)]
    for text, loc in outside:
        reads.record(loc, text)
    named = [t for t in tables if t.titles or TRACEABILITY_TITLE in compact(t.name)]
    candidates = named or [t for t in tables if t.headings and outside]
    if len(candidates) > 1:
        described = [t for t in candidates if t.headings]
        if len(described) != 1:
            form.cite_scope(reads.record)
            return LocateIssue("unknown", "原件有多张候选追溯表，尚不能确定各区域所属的表")
        candidates = described
    if not candidates:
        form.cite_scope(reads.record)
        if not outside:
            if form.unread:
                return LocateIssue("unknown", "原件仍有未读内容，尚未核实“供应商零件追溯”表")
            return LocateIssue("absent", "原件中未见标题为“供应商零件追溯”的表")
        if tables or form.unread or len(form.entries) > len(outside):
            return _ungrouped(form, reads, areas)
        findings = AreaFindings(missing=list(areas))
        return findings
    table = candidates[0]
    for point in table.titles:
        table.cell(reads, point)
    if not table.titles:
        form.cite_scope(reads.record)
    if len({row for row, _, _ in table.headings}) != len(table.headings) or len({name for _, _, name in table.headings}) != len(table.headings):
        return LocateIssue("unknown", "追溯区域标题同行并列或重复，无法确定各区边界")
    findings = table.areas(reads)
    if findings.untitled or findings.missing or findings.holes:
        form.cite_scope(reads.record)
        # Missing words or apparently empty lines are not established when a drawing
        # or a continuation page outside the chosen grid may contain those values.
        outside_grid = fmt == ".docx" and form.unread or fmt == ".pdf" and (form.unread or len(doc.snapshot["pages"]) > 1 and not (prepared and len(tables) == 1))
        if outside_grid:
            for description in findings.untitled + findings.missing + findings.holes:
                area = description.split("”", 1)[0] + "”"
                message = area + "仍有未读取内容，无法确认区域或内部空洞"
                if message not in findings.unread:
                    findings.unread.append(message)
            findings.untitled.clear()
            findings.missing.clear()
            findings.holes.clear()
    if fmt == ".pdf" and data["coverage"].get("unresolved_pages"):
        findings.unread.append("原件仍有无法核实表格边界的页面")
    return findings


def _ungrouped(form: FormText, reads: OriginalReads, areas: dict[str, tuple[str, ...]]) -> AreaFindings:
    """Only headings/values with a local association can prove anything outside a physical grid."""
    results = AreaFindings()
    seen: set[str] = set()
    for text, loc in form.entries:
        for line in text.splitlines():
            key, _, value = compact(line).partition(":")
            area = NUMBERING.sub("", key)
            if area not in areas:
                continue
            seen.add(area)
            reads.record(loc, line)
            if value and placeholder(value):
                # Quote the printed value of this one line, not its comparison form.
                written = re.split(r"[:：﹕︓]", line, maxsplit=1)[-1].strip().rstrip(":：﹕︓")
                description = f"“{area}”填“{written}”"
                source = reads.record(loc, line)
                if description in results.witnesses:
                    # The same placeholder written again in this area is one finding citing every place.
                    _, sources, observed = results.witnesses[description]
                    results.witnesses[description] = (area, (*sources, source), observed)
                    continue
                results.placeholders.append(description)
                results.witnesses[description] = (area, (source,), f"“{area}”标题后填的是“{written}”")
    for area in areas:
        if area not in seen:
            if form.unread:
                results.unread.append(area)
            else:
                # Only the line forms above were read; the area may still be written another way.
                results.untitled.append(f"“{area}”（未见单独成行或“名称：内容”写法的该区域标题）")
    if seen or form.unread:
        results.unread.append("未能把各区对应到一张已识别的追溯表，不能核实各区内容和内部空洞")
    return results
