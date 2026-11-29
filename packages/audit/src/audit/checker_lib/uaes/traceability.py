"""Evaluate the five physical areas of the UAES component traceability form."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from documents.original import Original
from documents.read_limits import ReadLimits
from documents.table.address import ref
from documents.table.reader import visual_region
from openpyxl.utils.cell import coordinate_to_tuple

from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.tables import PLACEHOLDERS
from audit.checker_lib.uaes.visual import read_visual_fields
from audit.clauses import Verdict, ng, ok, unable
from audit.contracts import AuditInput
from audit.evidence import cell_locator
from audit.pdf_tables import prepare_pdf_workbook
from audit.tools.compare import compact
from audit.tools.read import FormText

TRACEABILITY_TITLE = "供应商零件追溯"
# Each area with the template's own labels and hints; text left after removing them is content.
TRACEABILITY_AREAS = {
    "基本信息": (
        "供应商",
        "零件名称",
        "零件号码",
        "事业部",
        "项目名称",
        "工厂",
        "物料类型",
        "零件等级",
        "追溯等级",
        "零件照片",
        "本体追溯说明",
        "二维码、钢印、标签 …",
    ),
    "分供方追溯": (
        "子零件名称",
        "子零件供应商",
        "是否有PTC特性？",
        "追溯等级\n（单件追溯；批次追溯）",
        "可追溯的信息\n（描述可追溯的内容，可增加附件）",
        "最小可追溯数量",
        "追溯风险评估",
        "子零件",
        "…",
    ),
    "生产过程追溯": (
        "工序名称",
        "是否有关键特性？\n(PGQP1定义的关键特性)",
        "追溯方法",
        "追溯内容",
        "检测数据/关键参数是否\n上传MES系统？",
        "最小可追溯数量",
        "追溯风险评估",
    ),
    "交付追溯": ("最小包装标签", "包装箱标签", "托盘标签", "照片", "生产批次", "供应商发货批次与联电看板批次关联说明"),
    "追溯状态总结": ("优点", "弱点", "后续计划"),
}


UNFILLED_MARKS = "□☐█■▇▆"


NUMBERING = re.compile(r"^[\(（]?\d+[\.．、\)）]?")


SIGN_FIELDS = {
    "supplier_signature": "文件中代表供应商的签署栏（编制、审核、批准、供应商签字等）有手写签字或电子手写签名；打印体姓名、空白不算。",
    "supplier_seal": "文件中有供应商的有效印章（公章、受控章或电子签章）；只有“盖章处”文字或空白盖章栏不算。",
}


def placeholder(text: str) -> bool:
    """A cell that writes only a placeholder word or unfilled marks."""
    own = compact(text)
    return own in PLACEHOLDERS or (bool(own) and all(char in UNFILLED_MARKS for char in own))


ANYWHERE = {
    "any_handwriting": "图中任何位置（单元格、图片或图形内）有手写笔迹的签名，包括嵌入的手写签名图片；打印或印刷的文字和姓名、照片、产品图、标签、二维码、印刷标志都不算。",
    "any_imprint": "图中任何位置有实际盖上的印章印迹或电子签章图形；印刷标志、照片、产品图、标签、二维码以及“盖章处”等文字都不算。",
}


def supplier_signoff(item: AuditInput, reads: OriginalReads) -> Verdict:
    """First establish a mark anywhere, then check whether it belongs to the supplier."""
    whole, failure = read_visual_fields(item, ANYWHERE, existential_fields=tuple(ANYWHERE), native=False)
    reads.include(whole.sources)
    if failure:
        return Verdict(failure.status, "供应商签署栏的签字和印章未能读取：" + failure.reason, None)
    fields = (("手写签字", "any_handwriting", "supplier_signature"), ("供应商有效印章", "any_imprint", "supplier_seal"))
    absent = [name for name, key, _ in fields if whole.sources and whole.state(key) == "absent"]
    unknown: list[str] = []
    if len(absent) < len(fields):
        block, failure = read_visual_fields(item, SIGN_FIELDS, existential_fields=tuple(SIGN_FIELDS), native=False)
        reads.include(block.sources)
        if failure and not absent:
            return Verdict(failure.status, "供应商签署栏的签字和印章未能读取：" + failure.reason, None)
        for name, _, key in fields:
            observed = block.state(key) if block.sources and not failure else "unknown"
            if name in absent and observed == "present":
                absent.remove(name)
                unknown.append(name + "（整件与签署区的观察冲突）")
            elif name not in absent:
                if observed == "absent":
                    absent.append(name)
                elif observed != "present":
                    unknown.append(name)
    if absent:
        reason = "代表供应商的签署栏缺少" + "、".join(absent)
        if failure:
            reason += "；签署区读取失败：" + failure.reason
        elif unknown:
            reason += "；尚未核实" + "、".join(unknown)
        return ng(reason, None)
    if unknown:
        return unable("供应商签署栏尚未核实" + "、".join(unknown), None)
    return ok("代表供应商的签署栏有手写签字和供应商印章", None)


_HEADERS = {compact(label) for labels in TRACEABILITY_AREAS.values() for label in labels}
_FOOTER = re.compile(r"(?:供应商)?(?:签署|签字|盖章|编制|审核|批准)(?:人|栏|处)?")


def _title(text: str) -> bool:
    return any(compact(line) in {TRACEABILITY_TITLE, TRACEABILITY_TITLE + "表"} for line in text.splitlines())


def _substance(value: str, area: str) -> bool:
    if value in _HEADERS or re.fullmatch(r"追溯(?:信息|内容)?说明", value):
        return False
    rest = value
    for label in sorted(map(compact, TRACEABILITY_AREAS[area]), key=len, reverse=True):
        rest = rest.replace(label, "")
    letters = re.sub(r"[\W_]+", "", rest)
    return bool(letters and (rest == value or not letters.isdigit()))


@dataclass
class AreaFindings:
    missing: list[str] = field(default_factory=list)
    holes: list[str] = field(default_factory=list)
    placeholders: list[str] = field(default_factory=list)
    unread: list[str] = field(default_factory=list)

    def result(self) -> Verdict:
        problems = []
        for label, severity, entries in (("区域整块缺失", "（致命）", self.missing), ("局部空洞", "（主要）", self.holes), ("填占位词", "", self.placeholders)):
            if entries:
                problems.append(f"{label}{len(entries)}处{severity}：" + "；".join(entries))
        if self.unread:
            problems.append("尚未核实：" + "；".join(self.unread))
        if self.missing or self.holes or self.placeholders:
            return ng("。".join(problems), None)
        if self.unread:
            return unable("。".join(problems), None)
        return ok("供应商零件追溯表五个区域均有实质内容，无内部整行或整列空洞及占位词", None)


class TraceTable:
    """Physical table anchors including merged extents, uncertainty and drawing coverage."""

    def __init__(self, data: dict[str, Any], fmt: str, *, prepared: bool):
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
            if (area := NUMBERING.sub("", compact(raw))) in TRACEABILITY_AREAS:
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

    def cell(self, reads: OriginalReads, point: tuple[int, int]) -> None:
        if location := self.location(*point):
            reads.record(location, self.cells.get(point, ("", "known"))[0])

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
        for area in TRACEABILITY_AREAS:
            if area in present:
                continue
            # Retain the inspected scope for negative evidence; a sheet can have only its title.
            result.missing.append(f"“{area}”（表中没有该区域）")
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
            if state in {"known", "unknown_excel_error"} and placeholder(value):
                placeholders.append(point)
                self.cell(reads, point)
                result.placeholders.append(f"“{area}”{self.place(point)}填“{raw}”")
            elif state != "known":
                unknown.append(point)
                self.cell(reads, point)
            elif not _title(raw) and _substance(value, area):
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
                result.missing.append(bounds + "只有模板、空格或占位词")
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
                    result.holes.append(detail + "整" + name + "未填写")


def trace_content(doc: Original, form: FormText, reads: OriginalReads) -> Verdict:
    data = doc.snapshot
    fmt = data["source"]["format"]
    if fmt == ".pdf" and len(data["tables"]) > 1 and not data["coverage"]["unresolved_pages"]:
        try:
            data = prepare_pdf_workbook(str(doc.path), data, ReadLimits())
        except (OSError, ValueError, RuntimeError):
            return Verdict("ERR", "无法读取跨页追溯表，尚未取得该表的区域结论。", None)
    prepared = data.get("prepared_format") == "xlsx"
    tables = [TraceTable(t, fmt, prepared=prepared) for t in data["tables"]]
    outside = [(value, loc) for value, loc in form.entries if loc["kind"] in {"docx_paragraph", "pdf_block"} and _title(value)]
    for text, loc in outside:
        reads.record(loc, text)
    named = [t for t in tables if t.titles or TRACEABILITY_TITLE in compact(t.name)]
    candidates = named or [t for t in tables if t.headings and outside]
    if len(candidates) > 1:
        described = [t for t in candidates if t.headings]
        if len(described) != 1:
            form.cite_scope(reads.record)
            return unable("原件有多张候选追溯表，尚不能确定各区域所属的表", None)
        candidates = described
    if not candidates:
        form.cite_scope(reads.record)
        if not outside:
            if form.unread:
                return unable("原件仍有未读内容，尚未核实“供应商零件追溯”表", None)
            return ng("原件中没有“供应商零件追溯”表", None)
        if tables or form.unread or len(form.entries) > len(outside):
            return _ungrouped(form, reads)
        findings = AreaFindings(missing=list(TRACEABILITY_AREAS))
        return findings.result()
    table = candidates[0]
    for point in table.titles:
        table.cell(reads, point)
    if not table.titles:
        form.cite_scope(reads.record)
    if len({row for row, _, _ in table.headings}) != len(table.headings) or len({name for _, _, name in table.headings}) != len(table.headings):
        return unable("追溯区域标题同行并列或重复，无法确定各区边界", None)
    findings = table.areas(reads)
    if findings.missing or findings.holes:
        form.cite_scope(reads.record)
        # Missing words or apparently empty lines are not established when a drawing
        # or a continuation page outside the chosen grid may contain those values.
        outside_grid = fmt == ".docx" and form.unread or fmt == ".pdf" and (form.unread or len(doc.snapshot["pages"]) > 1 and not (prepared and len(tables) == 1))
        if outside_grid:
            for description in findings.missing + findings.holes:
                area = description.split("”", 1)[0] + "”"
                message = area + "仍有未读取内容，无法确认区域或内部空洞"
                if message not in findings.unread:
                    findings.unread.append(message)
            findings.missing.clear()
            findings.holes.clear()
    if fmt == ".pdf" and data["coverage"].get("unresolved_pages"):
        findings.unread.append("原件仍有无法核实表格边界的页面")
    return findings.result()


def _ungrouped(form: FormText, reads: OriginalReads) -> Verdict:
    """Only headings/values with a local association can prove anything outside a physical grid."""
    results = AreaFindings()
    seen: set[str] = set()
    for text, loc in form.entries:
        for line in text.splitlines():
            key, _, value = compact(line).partition(":")
            area = NUMBERING.sub("", key)
            if area not in TRACEABILITY_AREAS:
                continue
            seen.add(area)
            reads.record(loc, line)
            if value and placeholder(value):
                results.placeholders.append(f"“{area}”填“{value}”")
    for area in TRACEABILITY_AREAS:
        if area not in seen:
            (results.unread if form.unread else results.missing).append(area)
    if seen or form.unread:
        results.unread.append("原件没有可唯一确定的五区行列边界，不能核实各区内容和内部空洞")
    return results.result()
