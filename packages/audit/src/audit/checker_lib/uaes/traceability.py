"""UAES U18 clause checks."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from openpyxl.utils.cell import get_column_letter

from audit.checker_lib.excel_agent import rule
from audit.checker_lib.uaes import records
from audit.checker_lib.uaes.excel import compact, unable
from audit.checker_lib.uaes.records import _NUMBERING, UaesDocxAgent, UaesRecordAgent
from audit.checker_lib.uaes.resources import records as resources
from audit.engine.rule_engine import Cell, GuardStop, RuleContext, Sheet

# TRACE:1 names these placeholder words; a hollow box or a black block is unfilled as well.
PLACEHOLDER_WORDS = (
    "见附表", "见附件", "待定", "TBD", "NA", "N/A", "—", "-", "/", "同上", "见上", "略", "*", "待补", "后续提供", "XX", "XXXX", "123456",
    "#N/A", "#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#NUM!", "#NULL!",
)  # fmt: skip


UNFILLED_MARKS = "□☐█■▇▆"


NUMBERING = re.compile(r"^[\(（]?\d+[\.．、\)）]?")


SIGN_FIELDS = {
    "supplier_signature": "文件中代表供应商的签署栏（编制、审核、批准、供应商签字等）有手写签字或电子手写签名；打印体姓名、空白不算。",
    "supplier_seal": "文件中有供应商的有效印章（公章、受控章或电子签章）；只有“盖章处”文字或空白盖章栏不算。",
}


PLACEHOLDERS = {compact(word) for word in PLACEHOLDER_WORDS}


def placeholder(text: str) -> bool:
    """A cell that writes only a placeholder word or unfilled marks."""
    own = compact(text)
    return own in PLACEHOLDERS or (bool(own) and all(char in UNFILLED_MARKS for char in own))


def read_scope(path: str) -> str:
    """What a whole-original image reading looked at: every worksheet with its cells and drawing layer, or every page."""
    suffix = Path(path).suffix.lower()
    if suffix == ".pdf":
        import fitz

        with fitz.open(path) as document:
            return f"已逐页看过原件全部{len(document)}页"
    if suffix == ".xls":
        import xlrd

        with xlrd.open_workbook(path, on_demand=True) as book:
            count = len(book.sheet_names())
    else:
        from openpyxl import load_workbook

        workbook = load_workbook(path, read_only=True)
        count = len(workbook.sheetnames)
        workbook.close()
    return f"已逐表看过原件全部{count}个工作表（单元格及图片、图形等绘图层）"


# What an image of a worksheet or page shows anywhere, asked of every worksheet or page. A plain visual fact: a sheet without
# any signing block answers "no", where the signing-block facts (SIGN_FIELDS) can only answer "cannot tell".
ANYWHERE = {
    "any_handwriting": "图中任何位置（单元格、图片或图形内）有手写笔迹的签名，包括嵌入的手写签名图片；打印或印刷的文字和姓名、照片、产品图、标签、二维码、印刷标志都不算。",
    "any_imprint": "图中任何位置有实际盖上的印章印迹或电子签章图形；印刷标志、照片、产品图、标签、二维码以及“盖章处”等文字都不算。",
}


def signature(agent: UaesTraceability | UaesTraceabilityDocx) -> tuple[str, str]:
    """The supplier's handwritten signature and seal, looked for in the whole original.

    Every worksheet (its cells and drawing layer, printed whole) or page is read, and one sighting anywhere is enough. When
    every one was read and none shows any handwritten signature, or any imprint, the original lacks it: the product owner
    decided (2026-11-24) that a complete reading which finds no signature or seal fails the clause. Only what is seen
    somewhere is then read again as the supplier's signing block. A worksheet or page that could not be read, or a reading
    the two observations do not agree on, keeps the fact open for a person."""

    def scope() -> str:
        try:
            return "：" + read_scope(str(agent.audit_file.file_url)) + "，均未见"
        except Exception:
            return ""

    try:
        seen, _unreadable = agent._from_legacy(lambda agent: agent.visual_observation(ANYWHERE, existential_fields=tuple(ANYWHERE)))
        absent = [name for name, field in (("手写签字", "any_handwriting"), ("供应商有效印章", "any_imprint")) if seen.get(field) is False]
        if absent:
            return "NG", "代表供应商的签署栏缺少" + "、".join(absent) + scope() + "（原件图像目视识读，请对照原件核实）"
        values, _unreadable = agent._from_legacy(lambda agent: agent.visual_observation(SIGN_FIELDS, existential_fields=tuple(SIGN_FIELDS)))
    except GuardStop as stop:
        return stop.status, "供应商签署栏的签字和印章未能读取：" + stop.message.rstrip("。")
    missing = [name for name, value in (("手写签字", values.get("supplier_signature")), ("供应商有效印章", values.get("supplier_seal"))) if value is False]
    if missing:
        return "NG", "代表供应商的签署栏缺少" + "、".join(missing) + scope() + "（原件图像目视识读，请对照原件核实）"
    if any(values.get(field) is not True for field in SIGN_FIELDS):
        return "UNABLE", "供应商签署栏的签字或印章尚未能从原件核实，需人工复核"
    return "PASS", "代表供应商的签署栏有手写签字和供应商印章"


class UaesTraceability(UaesRecordAgent):
    """The reader and clause checks of this document type."""

    DOCUMENT_MODULE = resources.TRACEABILITY

    @staticmethod
    def substance(text: str, labels: tuple[str, ...]) -> str:
        """What a cell writes beyond the template's labels; a numbered label stub is no content."""
        rest, stripped = text, False
        for label in sorted((compact(label) for label in labels), key=len, reverse=True):
            if label and label in rest:
                rest, stripped = rest.replace(label, ""), True
        rest = re.sub(r"[\W_]+", "", rest)
        return "" if stripped and rest.isdigit() else rest

    def areas(self, sheet: Sheet) -> tuple[str, str]:
        """Each of the five areas of one titled sheet, by its heading, holds content."""
        headings: dict[str, Cell] = {}
        for cell in self.cells(sheet):
            name = _NUMBERING.sub("", self.text(cell))
            for area in resources.TRACEABILITY_AREAS:
                if name == compact(area) and area not in headings:
                    headings[area] = cell
        missing = [area for area in resources.TRACEABILITY_AREAS if area not in headings]
        if missing:
            return "NG", f"“{sheet.title}”中没有{'、'.join(f'“{area}”' for area in missing)}区域"
        order = sorted(headings.items(), key=lambda item: item[1].row_index)
        pictured = {anchor._from.row + 1 for image in getattr(sheet.ws, "_images", []) if (anchor := getattr(image, "anchor", None)) is not None and hasattr(anchor, "_from")}
        for index, (area, heading) in enumerate(order):
            heading.value()
            last = order[index + 1][1].row_index - 1 if index + 1 < len(order) else self.extent(sheet)[0]
            content = [
                cell
                for cell in self.cells(sheet, row_min=heading.row_index, row_max=last)
                if (cell.row_index, cell.col_index) != (heading.row_index, heading.col_index) and self.substance(self.text(cell), resources.TRACEABILITY_AREAS[area])
            ]
            if content:
                content[0].value()
                continue
            where = f"“{sheet.title}”第{heading.row_index}至{last}行"
            if any(heading.row_index <= row <= last for row in pictured):
                return "UNABLE", f"“{area}”区域（{where}）只有图片，没有文字内容，图片是否为追溯内容需人工确认"
            if Path(str(self.audit_file.file_url)).suffix.lower() in {".xls", ".pdf"} and (reason := self.unseen()):
                return "UNABLE", f"“{area}”区域（{where}）没有读到文字内容；{reason}，需人工复核"
            return "NG", f"“{area}”区域（{where}）只有模板标签，没有填写内容"
        return "PASS", f"“{sheet.title}”的" + "、".join(f"“{area}”（第{cell.row_index}行起）" for area, cell in order) + "五个区域均有内容"

    @rule("供应商零件追溯五个区域须有实际内容")
    def rule_1(self, ctx: RuleContext):
        wanted = compact(resources.TRACEABILITY_TITLE)
        titled = [sheet for sheet in self.sheets(ctx) if wanted in compact(sheet.title) or any(wanted in self.text(cell) for cell in self.cells(sheet, row_max=5))]
        if not titled:
            return self.absent("“供应商零件追溯”表")
        outcomes = [self.areas(sheet) for sheet in titled]
        for status, message in outcomes:
            if status == "PASS":
                return "PASS", f"供应商零件追溯表{message}。"
        for status, message in outcomes:
            if status == "UNABLE":
                raise unable(f"供应商零件追溯表{message}。")
        return "NG", f"供应商零件追溯表{outcomes[0][1]}。"

    def pictured(self, sheet: Sheet) -> set[tuple[int, int]]:
        return {(anchor._from.row + 1, anchor._from.col + 1) for image in getattr(sheet.ws, "_images", []) if (anchor := getattr(image, "anchor", None)) is not None and hasattr(anchor, "_from")}

    READER = records

    @rule("供应商零件追溯表五个区域实质内容与供应商签章")
    def trace_1(self, ctx: RuleContext):
        title = compact(self.READER.resources.TRACEABILITY_TITLE)
        areas = set(self.READER.resources.TRACEABILITY_AREAS)
        candidates = []
        for sheet in self.sheets(ctx):
            cells = self.cells(sheet)
            labels = [cell for cell in cells if NUMBERING.sub("", self.text(cell)) in areas]
            first = min((cell.row_index for cell in labels), default=sheet.ws.max_row)
            printed = next(
                (cell for cell in cells if cell.row_index <= first and any(compact(line) in {title, title + "表"} for line in str(cell.ws.cell(cell.row_index, cell.col_index).value).splitlines())),
                None,
            )
            if printed is not None or title in compact(sheet.title):
                # Identify the form by its headings, not by how favorable its outcome is.
                candidates.append((sheet, labels, printed))
        if not candidates:
            return self.absent("“供应商零件追溯”表")
        if len(candidates) > 1:
            marked = [candidate for candidate in candidates if candidate[1]]
            if len(marked) != 1:
                return "UNABLE", "原件存在多张同标题表，不能唯一确定待核的五个追溯区域。"
            candidates = marked
        sheet, labels, printed = candidates[0]
        if printed is not None:
            printed.value()
        if len({cell.row_index for cell in labels}) != len(labels) or len({NUMBERING.sub("", self.text(cell)) for cell in labels}) != len(labels):
            return "UNABLE", "追溯区域标题同行并列或重复，无法确定各区边界。"
        whole, holes, fillers, unread = self.area_findings(sheet)
        status, sign = self.signed()
        problems = [
            *([f"区域整块缺失{len(whole)}处（致命）：" + "；".join(whole)] if whole else []),
            *([f"局部空洞{len(holes)}处（主要）：" + "；".join(holes[:8])] if holes else []),
            *([f"填占位词{len(fillers)}处：" + "；".join(fillers[:8])] if fillers else []),
            *([sign] if status == "NG" else []),
        ]
        if problems:
            return "NG", "供应商零件追溯表" + "。".join(problems) + "。"
        if unread:
            return "UNABLE", "供应商零件追溯表" + "；".join(unread) + "，需人工复核。"
        return status, "供应商零件追溯表五个区域均有实质内容，无内部整行或整列空洞及占位词；" + sign + "。"

    def signed(self) -> tuple[str, str]:
        return signature(self)

    def area_findings(self, sheet: Sheet) -> tuple[list[str], list[str], list[str], list[str]]:
        """(whole areas missing, local holes, placeholder cells, unread areas) of one titled sheet."""
        labels_of = self.READER.resources.TRACEABILITY_AREAS
        headers = {compact(label) for names in labels_of.values() for label in names}
        headings: dict[str, Any] = {}
        for cell in self.cells(sheet):
            name = NUMBERING.sub("", self.text(cell))
            for area in labels_of:
                if name == compact(area) and area not in headings:
                    headings[area] = cell
        whole = [f"“{area}”（原件中没有该区域）" for area in labels_of if area not in headings]
        holes: list[str] = []
        fillers: list[str] = []
        unread: list[str] = []
        pictures = self.pictured(sheet)
        order = sorted(headings.items(), key=lambda item: item[1].row_index)
        for index, (area, heading) in enumerate(order):
            heading.value()
            last = order[index + 1][1].row_index - 1 if index + 1 < len(order) else self.extent(sheet)[0]
            cells = [cell for cell in self.cells(sheet, row_min=heading.row_index, row_max=last) if (cell.row_index, cell.col_index) != (heading.row_index, heading.col_index)]
            # Signing is a separate requirement; its printed fields/names are not summary data.
            footer = next((c.row_index for c in cells if re.fullmatch(r"(?:供应商)?(?:签署|签字|盖章|编制|审核|批准)(?:人|栏|处)?", self.text(c))), None)
            if footer is not None:
                last = footer - 1
                cells = [cell for cell in cells if cell.row_index <= last]
            content, labels = [], []
            for cell in cells:
                text = self.text(cell)
                if placeholder(text):
                    fillers.append(f"“{area}”{cell.ws.cell(cell.row_index, cell.col_index).coordinate}填“{cell.ws.cell(cell.row_index, cell.col_index).value}”")
                elif text not in headers and not re.fullmatch(r"追溯(?:信息|内容)?说明", text) and self.substance(text, labels_of[area]):
                    content.append(cell)
                else:
                    labels.append(cell)
            images = [place for place in pictures if heading.row_index <= place[0] <= last]
            where = f"“{sheet.title}”第{heading.row_index}至{last}行"
            if not content:
                if images:
                    unread.append(f"“{area}”区域（{where}）只有图片，没有文字内容，图片是否为追溯内容需人工确认")
                    continue
                if Path(str(self.audit_file.file_url)).suffix.lower() in {".xls", ".pdf"} and (reason := self.unseen()):
                    unread.append(f"“{area}”区域（{where}）没有读到文字内容；{reason}")
                    continue
                whole.append(f"“{area}”（{where}只有模板标签，实质内容为0）")
                continue
            for cell in content:
                cell.value()
            # Only positions BETWEEN substantive entries can be local holes. A
            # sheet's styled extent, a header or a numbered template stub must
            # not extend the occupied interval. Merged cells occupy their span.
            anchors = {(cell.row_index, cell.col_index) for cell in content} | set(images)
            if not anchors:
                continue
            bins: dict[int, set[int]] = {0: set(), 1: set()}
            cover: dict[int, set[int]] = {0: set(), 1: set()}
            merged = list(getattr(sheet.ws.merged_cells, "ranges", ()))
            first_data = min(r for r, _ in anchors)
            col_headers = {cell.col_index: cell for cell in labels if cell.row_index < first_data}
            grid = len(col_headers) > 1
            for is_data, points in ((True, anchors), (False, [(c.row_index, c.col_index) for c in labels])):
                for r, c in points:
                    span = next((m for m in merged if m.min_row <= r <= m.max_row and m.min_col <= c <= m.max_col), None)
                    rows = range(max(heading.row_index, span.min_row), min(last, span.max_row) + 1) if span else (r,)
                    cols = range(span.min_col, span.max_col + 1) if span else (c,)
                    if is_data:
                        bins[0].update(rows)
                        bins[1].update(cols)
                    # In key/value forms a label column or section header is
                    # structure, not a missing value. In a grid only data count.
                    if is_data or not grid:
                        cover[0].update(rows)
                        cover[1].update(cols)
            for axis in (0, 1):
                used = bins[axis]
                for index in range(min(used) + 1, max(used)):
                    if index in cover[axis]:
                        continue
                    if axis == 0:
                        coord = (index, min(c for _, c in anchors))
                        detail = f"第{index}行"
                    else:
                        coord = (first_data, index)
                        label = col_headers.get(index)
                        detail = f"第{index}列" + (f"（{self.text(label)}）" if label else "")
                    sheet.cell(*coord).value()
                    holes.append(f"“{area}”{detail}整{'行' if axis == 0 else '列'}未填写")
        return whole, holes, fillers, unread


class UaesTraceabilityDocx(UaesDocxAgent):
    """Inspect explicit grid boundaries in Word without turning unread content into absence."""

    @rule("供应商零件追溯五个区域须有实际内容")
    def rule_1(self):
        facts = self.native()
        facts.require_text(resources.TRACEABILITY_TITLE)
        for name in resources.TRACEABILITY_AREAS:
            facts.field((name,), title=(resources.TRACEABILITY_TITLE,))
        return "PASS", "已读取供应商零件追溯五个区域的对应内容。"

    def without_area_table(self):
        """A Word original whose five areas are not the headings of one table: fillers and the signing block only."""
        facts = self.native()
        resources = self.READER.resources
        facts.require_text(resources.TRACEABILITY_TITLE)
        fillers = []
        for name in resources.TRACEABILITY_AREAS:
            value = facts.field((name,), title=(resources.TRACEABILITY_TITLE,))
            if placeholder(str(value)):
                fillers.append(f"“{name}”填“{value}”")
        try:
            values, _unreadable = self.visual_observation(SIGN_FIELDS)
        except GuardStop as stop:
            status, sign = stop.status, "供应商签署栏的签字和印章未能读取：" + stop.message.rstrip("。")
        else:
            missing = [name for name, value in (("手写签字", values.get("supplier_signature")), ("供应商有效印章", values.get("supplier_seal"))) if value is False]
            if missing:
                status, sign = "NG", "代表供应商的签署栏缺少" + "、".join(missing)
            elif any(value is None for value in values.values()):
                status, sign = "UNABLE", "供应商签署栏的签字或印章尚未能从原件核实，需人工复核"
            else:
                status, sign = "PASS", "代表供应商的签署栏有手写签字和供应商印章"
        if status == "NG" or fillers:
            return "NG", "供应商零件追溯表" + "；".join([*([f"填占位词：{'、'.join(fillers)}"] if fillers else []), *([sign] if status == "NG" else [])]) + "。"
        return "UNABLE", "Word原件读到五个区域的内容，但未核对整行或整列空洞；" + sign + "，需人工复核。"

    def _from_legacy(self, read: Any) -> Any:
        return read(self)

    READER = records

    @rule("供应商零件追溯表五个区域实质内容与供应商签章")
    def trace_1(self) -> tuple[str, str]:
        facts = self.native()
        resources = self.READER.resources
        facts.require_text(resources.TRACEABILITY_TITLE)
        labels_of = resources.TRACEABILITY_AREAS
        areas = {compact(name): name for name in labels_of}
        candidates = []
        for table in facts.data.get("tables", ()):
            headings = {}
            for row in range(1, table["rows"] + 1):
                for col in range(1, table["cols"] + 1):
                    address = f"{get_column_letter(col)}{row}"
                    cell = table["cells"].get(address, {})
                    if cell.get("anchor") == address and (name := areas.get(NUMBERING.sub("", compact(cell.get("value"))))):
                        if name in headings:
                            return "UNABLE", "原件同表重复列出追溯区域，尚不能确定各区域边界。"
                        headings[name] = (row, col)
            if set(headings) == set(labels_of):
                candidates.append((table, headings))
        if len(candidates) != 1:
            return self.without_area_table() if not candidates else ("UNABLE", "原件存在多张完整追溯表，尚不能确定本表。")
        table, headings = candidates[0]
        order = sorted((row, col, name) for name, (row, col) in headings.items())
        if len({row for row, _, _ in order}) != len(order):
            return "UNABLE", "同行有多个追溯区标题，尚不能确定各自的行列边界。"
        whole, holes, fillers = [], [], []
        sign_footer = re.compile(r"(?:供应商)?(?:签署|签字|盖章|编制|审核|批准)(?:人|栏|处)?")
        headers = set().union(*(set(map(compact, entries)) for entries in labels_of.values()))
        unread_grid = any(item.get("state") != "known" for item in table["cells"].values()) or bool(table.get("visual_evidence"))
        for index, (start, heading_column, name) in enumerate(order):
            facts.cell(table, start, heading_column)
            end = order[index + 1][0] - 1 if index + 1 < len(order) else table["rows"]
            used: set[tuple[int, int]] = set()
            ignored: set[tuple[int, int]] = set()
            for row in range(start, end + 1):
                row_cells = [(col, table["cells"].get(f"{get_column_letter(col)}{row}", {})) for col in range(1, table["cols"] + 1)]
                if any(sign_footer.fullmatch(compact(cell.get("value"))) for _, cell in row_cells):
                    break
                for col, cell in row_cells:
                    value = compact(cell.get("value"))
                    if not value or cell.get("state") != "known":
                        continue
                    address = f"{get_column_letter(col)}{row}"
                    if placeholder(value):
                        if cell.get("anchor") == address:
                            facts.cell(table, row, col)
                            fillers.append(f"{name}{address}填“{value}”")
                    elif value in headers or value in areas or NUMBERING.sub("", value) in areas:
                        ignored.add((row, col))
                    else:
                        facts.cell(table, row, col)
                        used.add((row, col))
            if not used:
                whole.append(name)
                continue
            first_row = min(row for row, _ in used)
            # A multi-column header is a grid: only content fills a data row or column.
            # A labelled key/value layout has real label cells between values.
            grid = len({col for row, col in ignored if start < row < first_row}) > 1
            for axis, label in ((0, "行"), (1, "列")):
                occupied = {coord[axis] for coord in used}
                covered = occupied if grid else occupied | {coord[axis] for coord in ignored if coord[0] >= first_row}
                for position in range(min(occupied) + 1, max(occupied)):
                    if position not in covered:
                        holes.append(f"{name}第{position}{label}空白")
        status, signer = signature(self)
        if (unread_grid or facts.has_unread_content()) and (whole or holes):
            return ("NG", signer) if status == "NG" else ("UNABLE", "追溯表含未能读取的单元格或图片，不能据此认定区域或局部空洞。")
        problems = [
            *([f"区域整块缺失{len(whole)}处：" + "、".join(whole)] if whole else []),
            *([f"局部空洞{len(holes)}处：" + "；".join(holes)] if holes else []),
            *([f"填占位词{len(fillers)}处：" + "；".join(fillers)] if fillers else []),
            *([signer] if status == "NG" else []),
        ]
        if problems:
            return "NG", "供应商零件追溯表：" + "；".join(problems) + "。"
        if unread_grid:
            return "UNABLE", "追溯表含尚不能核对的原件内容。"
        return status, "供应商零件追溯表五个区域均有实质内容，无内部整行或整列空洞；" + signer + "。"
