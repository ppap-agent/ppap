"""Read an original by location. Observation only: nothing here judges a clause.

Every read names where it looked, so a citation can be read again from the same original.
Locations are written the way an auditor would write them:

    工作表名!B7        one cell (a merged cell reads as its top-left cell)
    工作表名!A5:F9     a range
    page:3             a PDF page (text layer, or what is seen when the page is a scan)
    image:p3-2         the second picture placed on page 3 of a PDF
    paragraph:12       a Word paragraph, from 1
    table:1:3:2        a Word table cell: table, row, column, from 1
    image:xl/media/image2.emf   a picture embedded in the original
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import pickle
import re
import subprocess
import tempfile
import threading
import zipfile
from bisect import bisect_left
from collections.abc import Iterator
from concurrent.futures import Executor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime, time
from functools import cached_property
from itertools import pairwise
from pathlib import Path, PurePosixPath
from time import monotonic
from typing import Any
from xml.etree import ElementTree as ET

SPREADSHEETS = {".xlsx", ".xlsm", ".xls"}
WORD = {".docx", ".doc"}
IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
# The longest side of an image handed to the model.
MAX_PIXELS = 2200
# The shortest side a picture handed to the model may have.
SMALLEST = 96

_CELL = re.compile(r"^\$?([A-Za-z]{1,3})\$?(\d{1,7})$")
_XDR = "{http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"


class Unreadable(Exception):
    """The original or the location cannot be read. The message is written for the auditor."""


def column_letter(number: int) -> str:
    letters = ""
    while number:
        number, rest = divmod(number - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def parse_cell(ref: str) -> tuple[int, int]:
    match = _CELL.match(ref.strip())
    if not match:
        raise Unreadable(f"单元格写法不对：{ref}（应如 B7）")
    column = 0
    for letter in match.group(1).upper():
        column = column * 26 + ord(letter) - 64
    if int(match.group(2)) < 1:
        raise Unreadable(f"单元格行号必须从 1 开始：{ref}")
    return int(match.group(2)), column


def parse_range(ref: str) -> tuple[int, int, int, int]:
    start, _, end = ref.partition(":")
    r1, c1 = parse_cell(start)
    r2, c2 = parse_cell(end or start)
    return min(r1, r2), min(c1, c2), max(r1, r2), max(c1, c2)


def parse_clip(value: str | None) -> tuple[float, float, float, float] | None:
    """A part of a page: four fractions (left,top,right,bottom) or grid squares as drawn by --grid (C3 or C3:E5)."""
    if not value:
        return None
    if match := re.fullmatch(r"([A-Ja-j])(10|[1-9])(?::([A-Ja-j])(10|[1-9]))?", value.strip()):
        left, top = ord(match.group(1).upper()) - 65, int(match.group(2)) - 1
        right, bottom = (ord(match.group(3).upper()) - 65, int(match.group(4)) - 1) if match.group(3) else (left, top)
        return min(left, right) / 10, min(top, bottom) / 10, (max(left, right) + 1) / 10, (max(top, bottom) + 1) / 10
    try:
        left_, top_, right_, bottom_ = (float(part) for part in value.split(","))
    except ValueError:
        raise Unreadable(
            "--clip 写页面网格（--grid 画出的 A–J × 1–10，如 C3 或 C3:E5）或 左,上,右,下 四个 0 到 1 的比例，不是单元格。"
            "要看表格文件里的一块单元格区域：look render 文件 --sheet 工作表名 --range A1:S10"
        ) from None
    if not (0 <= left_ < right_ <= 1 and 0 <= top_ < bottom_ <= 1):
        raise Unreadable("clip 的边界必须在原页内")
    return left_, top_, right_, bottom_


def cell_name(row: int, column: int) -> str:
    return f"{column_letter(column)}{row}"


def shown(value: Any) -> str:
    """A cell value as the auditor reads it. 0 and FALSE are values, not blanks."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == time(0) else value.isoformat(sep=" ")
    if isinstance(value, (date, time)):
        return value.isoformat()
    return str(value)


def squeeze(text: str) -> str:
    """Text with all whitespace removed: how a quotation is compared with its source."""
    return re.sub(r"\s+", "", text)


@dataclass
class Sheet:
    name: str
    values: dict[tuple[int, int], Any]
    merged: list[tuple[int, int, int, int]]
    # Formula cells that carry no cached value: their value is unknown, not blank.
    formulas: dict[tuple[int, int], str] = field(default_factory=dict)
    hidden: bool = False
    comments: dict[tuple[int, int], str] = field(default_factory=dict)
    rich_cells: frozenset[tuple[int, int]] = frozenset()
    row_outline: dict[int, int] = field(default_factory=dict)
    indents: dict[tuple[int, int], int] = field(default_factory=dict)
    freeze_panes: str | None = None
    print_titles: str | None = None

    def occupied(self, anchor: tuple[int, int]) -> bool:
        return anchor in self.values or anchor in self.formulas or anchor in self.rich_cells

    def _occupied(self) -> Iterator[tuple[int, int]]:
        yield from self.values
        yield from self.formulas
        yield from self.comments
        yield from self.rich_cells
        for r1, c1, r2, c2 in self.merged:
            if self.occupied((r1, c1)):
                yield r2, c2

    @cached_property
    def rows(self) -> int:
        return max((row for row, _ in self._occupied()), default=0)

    @cached_property
    def columns(self) -> int:
        return max((column for _, column in self._occupied()), default=0)

    def anchor(self, row: int, column: int) -> tuple[int, int]:
        for r1, c1, r2, c2 in self.merged:
            if r1 <= row <= r2 and c1 <= column <= c2:
                return r1, c1
        return row, column

    def text(self, row: int, column: int) -> str | None:
        anchor = self.anchor(row, column)
        return None if anchor in self.rich_cells else shown(self.values.get(anchor))


def _read_cell_metadata(path: Path, sheets: list[Sheet], string_results: set[str]) -> None:
    """Resolve embedded values and explicitly cached empty strings that the workbook reader conflates."""
    candidates = {sheet.name: sheet for sheet in sheets if sheet.name in string_results or "#VALUE!" in sheet.values.values()}
    if not candidates:
        return
    with zipfile.ZipFile(path) as archive:
        parts = _relationships(archive, "xl/workbook.xml")
        for tab in ET.fromstring(archive.read("xl/workbook.xml")).iter(f"{_MAIN}sheet"):
            sheet = candidates.get(tab.get("name", ""))
            if sheet is None:
                continue
            _, part = parts[tab.attrib[f"{_R}id"]]
            row_number = 0
            rich = set()
            for row in ET.fromstring(archive.read(part)).iter(f"{_MAIN}row"):
                row_number = int(row.get("r") or row_number + 1)
                previous = ""
                for cell in row.iterfind(f"{_MAIN}c"):
                    previous = cell.get("r") or cell_name(row_number, parse_cell(previous)[1] + 1 if previous else 1)
                    if cell.get("t") == "str" and cell.findtext(f"{_MAIN}v") == "" and cell.find(f"{_MAIN}f") is not None:
                        key = parse_cell(previous)
                        sheet.formulas.pop(key, None)
                        sheet.values[key] = ""
                        continue
                    if cell.get("vm", "0") == "0" or cell.get("t") != "e" or cell.findtext(f"{_MAIN}v") != "#VALUE!" or cell.find(f"{_MAIN}f") is not None:
                        continue
                    key = parse_cell(previous)
                    sheet.values.pop(key, None)
                    rich.add(key)
            sheet.rich_cells = frozenset(rich)


def _xlsx_sheets(path: Path) -> list[Sheet]:
    from openpyxl import load_workbook

    cached = load_workbook(path, data_only=True)
    raw = load_workbook(path, data_only=False)
    sheets = []
    string_results: set[str] = set()
    for sheet in cached.worksheets:
        # _cells holds only the cells the file stores, so a sheet formatted to a million rows stays cheap.
        raw_sheet = raw[sheet.title]
        values, comments, indents = {}, {}, {}
        for key, cell in sheet._cells.items():
            has_value = cell.value not in (None, "")
            if has_value:
                values[key] = cell.value
            if cell.comment and cell.comment.text:
                comments[key] = cell.comment.text
            raw_cell = raw_sheet._cells.get(key)
            if not has_value and cell.data_type == "str":
                string_results.add(sheet.title)
            if (has_value or (raw_cell is not None and raw_cell.data_type == "f")) and cell.alignment:
                indent = int(getattr(cell.alignment, "indent", 0) or 0)
                if indent > 0:
                    indents[key] = indent
        formulas = {key: str(getattr(cell.value, "text", cell.value)) for key, cell in raw_sheet._cells.items() if cell.data_type == "f" and key not in values}
        merged = [(area.min_row, area.min_col, area.max_row, area.max_col) for area in sheet.merged_cells.ranges]
        row_outline = {
            int(row_idx): level
            for row_idx, dim in sheet.row_dimensions.items()
            if isinstance(row_idx, int) and (level := int(getattr(dim, "outline_level", 0) or getattr(dim, "outlineLevel", 0) or 0)) > 0
        }
        freeze_panes = str(sheet.freeze_panes) if sheet.freeze_panes else None
        print_titles = ",".join(part for part in (sheet.print_title_rows, sheet.print_title_cols) if part) or None
        sheets.append(
            Sheet(
                sheet.title,
                values,
                merged,
                formulas,
                sheet.sheet_state != "visible",
                comments,
                row_outline=row_outline,
                indents=indents,
                freeze_panes=freeze_panes,
                print_titles=print_titles,
            )
        )
    _read_cell_metadata(path, sheets, string_results)
    return sheets


def _xls_sheets(path: Path) -> list[Sheet]:
    import xlrd

    try:
        book = xlrd.open_workbook(str(path), formatting_info=True)
    except Exception:
        # Some files only open without formatting; merged areas are then unknown.
        book = xlrd.open_workbook(str(path))
    has_formats = bool(getattr(book, "formatting_info", False))
    xf_list = getattr(book, "xf_list", [])
    sheets = []
    for sheet in book.sheets():
        values: dict[tuple[int, int], Any] = {}
        indents: dict[tuple[int, int], int] = {}
        for row in range(sheet.nrows):
            for column in range(sheet.ncols):
                cell = sheet.cell(row, column)
                value: Any = cell.value
                if cell.ctype in (0, 6):
                    continue
                if cell.ctype == 3:
                    try:
                        value = xlrd.xldate_as_datetime(value, book.datemode)
                    except Exception:
                        pass
                elif cell.ctype == 4:
                    value = bool(value)
                elif cell.ctype == 5:
                    value = f"#错误({value})"
                values[(row + 1, column + 1)] = value
                if has_formats and cell.xf_index is not None and 0 <= cell.xf_index < len(xf_list):
                    indent = int(getattr(getattr(xf_list[cell.xf_index], "alignment", None), "indent_level", 0) or 0)
                    if indent > 0:
                        indents[(row + 1, column + 1)] = indent
        merged = [(r1 + 1, c1 + 1, r2, c2) for r1, r2, c1, c2 in getattr(sheet, "merged_cells", [])]
        comments = {(r + 1, c + 1): note.text for (r, c), note in sheet.cell_note_map.items() if note.text}
        row_outline = {int(row_idx) + 1: level for row_idx, info in getattr(sheet, "rowinfo_map", {}).items() if (level := int(getattr(info, "outline_level", 0) or 0)) > 0}
        freeze_panes = None
        if getattr(sheet, "panes_are_frozen", 0):
            r_split = int(getattr(sheet, "horz_split_pos", 0) or 0)
            c_split = int(getattr(sheet, "vert_split_pos", 0) or 0)
            if r_split or c_split:
                freeze_panes = cell_name(r_split + 1, c_split + 1)
        sheets.append(
            Sheet(
                sheet.name,
                values,
                merged,
                hidden=bool(getattr(sheet, "visibility", 0)),
                comments=comments,
                row_outline=row_outline,
                indents=indents,
                freeze_panes=freeze_panes,
            )
        )
    return sheets


def convert(source: Path, target: str, out: Path) -> Path:
    """Convert with LibreOffice. Used to see what a format cannot show directly."""
    out.mkdir(parents=True, exist_ok=True)
    result = out / f"{source.stem}.{target}"
    if result.is_file():
        return result
    with tempfile.TemporaryDirectory() as profile:
        try:
            subprocess.run(
                ["soffice", "--headless", f"-env:UserInstallation=file://{profile}", "--convert-to", target, "--outdir", str(out), str(source)],
                capture_output=True,
                timeout=240,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise Unreadable(f"转换失败：{source.name} → {target}（{type(error).__name__}）") from None
    if not result.is_file():
        raise Unreadable(f"转换失败：{source.name} → {target}")
    return result


_AFTER_SETUP = frozenset(
    "headerFooter rowBreaks colBreaks customProperties cellWatches ignoredErrors smartTags drawing legacyDrawing legacyDrawingHF picture oleObjects controls webPublishItems tableParts extLst".split()
)


def _print_copy(package: Path, sheet_name: str, area: str | None, out: Path) -> None:
    """A copy of a workbook that prints one sheet only, and with ``area`` that range alone on one page.

    Only what is printed changes (which sheets are visible, the print area, fit to page): cells,
    pictures and drawn shapes are the original's, so the page shows the range as the original draws it.
    """
    with zipfile.ZipFile(package) as archive:
        workbook = ET.fromstring(archive.read("xl/workbook.xml"))
        listed = workbook.find(f"{_MAIN}sheets")
        sheets = list(listed) if listed is not None else []
        chosen = [sheet for sheet in sheets if sheet.get("name") == sheet_name]
        if len(chosen) != 1:
            raise Unreadable(f"{package.name} 没有工作表「{sheet_name}」；有：{'、'.join(str(sheet.get('name')) for sheet in sheets)}")
        index = sheets.index(chosen[0])
        for sheet in sheets:
            sheet.set("state", "visible" if sheet is chosen[0] else "hidden")
        for view in workbook.findall(f"{_MAIN}bookViews/{_MAIN}workbookView"):
            view.set("activeTab", str(index))
            view.set("firstSheet", str(index))
        replaced = {}
        if area:
            names = workbook.find(f"{_MAIN}definedNames")
            if names is None:
                names = ET.Element(f"{_MAIN}definedNames")
                after = workbook.find(f"{_MAIN}sheets")
                workbook.insert(list(workbook).index(after) + 1 if after is not None else len(workbook), names)
            for name in list(names):
                if name.get("name") in {"_xlnm.Print_Area", "_xlnm.Print_Titles"} and name.get("localSheetId") in (None, str(index)):
                    names.remove(name)
            r1, c1, r2, c2 = parse_range(area)
            printed = ET.SubElement(names, f"{_MAIN}definedName", name="_xlnm.Print_Area", localSheetId=str(index))
            quoted = sheet_name.replace("'", "''")
            printed.text = f"'{quoted}'!${column_letter(c1)}${r1}:${column_letter(c2)}${r2}"
            _kind, part = _relationships(archive, "xl/workbook.xml").get(chosen[0].get(f"{_R}id", ""), ("", ""))
            if part not in archive.namelist():
                raise Unreadable(f"{package.name} 的工作表「{sheet_name}」画不出来")
            worksheet = ET.fromstring(archive.read(part))
            properties = worksheet.find(f"{_MAIN}sheetPr")
            if properties is None:
                properties = ET.Element(f"{_MAIN}sheetPr")
                worksheet.insert(0, properties)
            fit = properties.find(f"{_MAIN}pageSetUpPr")
            if fit is None:
                fit = ET.SubElement(properties, f"{_MAIN}pageSetUpPr")
            fit.set("fitToPage", "1")
            for old in worksheet.findall(f"{_MAIN}pageSetup") + worksheet.findall(f"{_MAIN}rowBreaks") + worksheet.findall(f"{_MAIN}colBreaks"):
                worksheet.remove(old)
            # A wide range lies better across the page, a tall one along it.
            wide = (c2 - c1 + 1) * 3 >= (r2 - r1 + 1)
            setup = ET.Element(f"{_MAIN}pageSetup", {"paperSize": "8", "orientation": "landscape" if wide else "portrait", "fitToWidth": "1", "fitToHeight": "1"})
            later = [position for position, child in enumerate(worksheet) if child.tag.removeprefix(_MAIN) in _AFTER_SETUP]
            worksheet.insert(later[0] if later else len(worksheet), setup)
            replaced[part] = ET.tostring(worksheet, encoding="utf-8", xml_declaration=True)
        replaced["xl/workbook.xml"] = ET.tostring(workbook, encoding="utf-8", xml_declaration=True)
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as copy:
            for info in archive.infolist():
                copy.writestr(info, replaced.get(info.filename, archive.read(info.filename)))


def _relationships(archive: zipfile.ZipFile, part: str) -> dict[str, tuple[str, str]]:
    """A part's relationships: id → (type, target part)."""
    folder, _, name = part.rpartition("/")
    path = f"{folder}/_rels/{name}.rels"
    if path not in archive.namelist():
        return {}
    found = {}
    for item in ET.fromstring(archive.read(path)).iter(f"{_REL}Relationship"):
        target = item.get("Target", "")
        resolved = target.lstrip("/") if target.startswith("/") else os.path.normpath(str(PurePosixPath(folder) / target))
        found[item.get("Id", "")] = (item.get("Type", "").rsplit("/", 1)[-1], resolved)
    return found


def _anchor_cells(anchor: ET.Element) -> tuple[str | None, str | None]:
    start = anchor.find(f"{_XDR}from")
    if start is None:
        return None, None
    r1 = int(start.findtext(f"{_XDR}row", "0") or 0) + 1
    c1 = int(start.findtext(f"{_XDR}col", "0") or 0) + 1
    at = cell_name(r1, c1)
    end = anchor.find(f"{_XDR}to")
    if end is None:
        return at, at
    r2 = int(end.findtext(f"{_XDR}row", "0") or 0) + 1
    if r2 > r1 and int(end.findtext(f"{_XDR}rowOff", "0") or 0) == 0:
        r2 -= 1
    c2 = int(end.findtext(f"{_XDR}col", "0") or 0) + 1
    if c2 > c1 and int(end.findtext(f"{_XDR}colOff", "0") or 0) == 0:
        c2 -= 1
    r2, c2 = max(r1, r2), max(c1, c2)
    return at, (f"{at}:{cell_name(r2, c2)}" if (r2, c2) != (r1, c1) else at)


def _workbook_drawings(path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Pictures and drawn shapes of a workbook, with the sheet, anchor cell and covered cell range."""
    pictures: list[dict[str, Any]] = []
    shapes: list[dict[str, Any]] = []
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if "xl/workbook.xml" not in names:
            return pictures, shapes
        parts = _relationships(archive, "xl/workbook.xml")
        seen = set()
        for sheet in ET.fromstring(archive.read("xl/workbook.xml")).iter(f"{_MAIN}sheet"):
            _kind, part = parts.get(sheet.get(f"{_R}id", ""), ("", ""))
            if part not in names:
                continue
            for kind, drawing in _relationships(archive, part).values():
                if drawing not in names:
                    continue
                if kind == "drawing":
                    media = _relationships(archive, drawing)
                    for anchor in ET.fromstring(archive.read(drawing)):
                        at, span = _anchor_cells(anchor)
                        for blip in anchor.iter(f"{_A}blip"):
                            _type, target = media.get(blip.get(f"{_R}embed", ""), ("", ""))
                            if target:
                                seen.add(target)
                                pictures.append({"name": target, "sheet": sheet.get("name"), "cell": at, "range": span})
                        text = "".join(node.text or "" for node in anchor.iter(f"{_A}t")).strip()
                        if anchor.find(f"{_XDR}cxnSp") is not None:
                            shapes.append({"sheet": sheet.get("name"), "cell": at, "range": span, "kind": "连线"})
                        elif anchor.find(f"{_XDR}sp") is not None or anchor.find(f"{_XDR}grpSp") is not None:
                            preset = next((geometry.get("prst") for geometry in anchor.iter(f"{_A}prstGeom")), None)
                            shapes.append({"sheet": sheet.get("name"), "cell": at, "range": span, "kind": "图形", "shape": preset, "text": text})
                elif kind == "vmlDrawing":
                    media = _relationships(archive, drawing)
                    vml = archive.read(drawing).decode("utf-8", errors="ignore")
                    for _attrs, body in _VML_SHAPE.findall(vml):
                        rel = re.search(r'(?:o:relid|r:id)\s*=\s*"([^"]+)"', body)
                        if not rel:
                            continue
                        _type, target = media.get(rel.group(1), ("", ""))
                        if not target:
                            continue
                        seen.add(target)
                        at = span = None
                        if anchored := re.search(r"<x:Anchor>\s*([0-9,\s]+)\s*</x:Anchor>", body):
                            nums = [int(x) for x in anchored.group(1).split(",") if x.strip().isdigit()]
                            if len(nums) == 8:
                                c1, _dx1, r1, _dy1, c2, dx2, r2, dy2 = nums
                                r1_1, c1_1 = r1 + 1, c1 + 1
                                r2_1 = max(r1_1, r2 + 1 - (1 if r2 > r1 and dy2 == 0 else 0))
                                c2_1 = max(c1_1, c2 + 1 - (1 if c2 > c1 and dx2 == 0 else 0))
                                at = cell_name(r1_1, c1_1)
                                span = f"{at}:{cell_name(r2_1, c2_1)}" if (r2_1, c2_1) != (r1_1, c1_1) else at
                        pictures.append({"name": target, "sheet": sheet.get("name"), "cell": at, "range": span})
        # Pictures no drawing anchors (headers, cell pictures, objects): present, place unknown.
        pictures += [{"name": name, "sheet": None, "cell": None, "range": None} for name in names if "/media/" in name and not name.endswith("/") and name not in seen]
    return pictures, shapes


_X14 = "{http://schemas.microsoft.com/office/spreadsheetml/2009/9/main}"
_VML_SHAPE = re.compile(r"<v:shape\b([^>]*)>(.*?)</v:shape>", re.S)
_CONTROL_KINDS = {"checkbox": "复选框", "radio": "选项按钮"}


def _workbook_controls(path: Path) -> list[dict[str, Any]]:
    """The check boxes and option buttons of a workbook: sheet, cell, whether ticked, and the text beside them.

    They are form controls, not cells, pictures or drawn shapes; a page printed from a converted copy may
    leave them out, so their state is read from the package itself.
    """
    found: list[dict[str, Any]] = []
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if "xl/workbook.xml" not in names:
            return found
        parts = _relationships(archive, "xl/workbook.xml")
        for sheet in ET.fromstring(archive.read("xl/workbook.xml")).iter(f"{_MAIN}sheet"):
            _kind, part = parts.get(sheet.get(f"{_R}id", ""), ("", ""))
            if part not in names:
                continue
            links = _relationships(archive, part)
            # Excel 2010 controls: the tick lives in a ctrlProp part, named by the control's alternative text and shape id.
            ticked: dict[str, str] = {}
            placed: dict[str, tuple[int, int]] = {}
            for control in ET.fromstring(archive.read(part)).iter(f"{_MAIN}control"):
                _type, prop = links.get(control.get(f"{_R}id", ""), ("", ""))
                if prop not in names:
                    continue
                state = ET.fromstring(archive.read(prop)).get("checked") or ""
                settings = control.find(f"{_MAIN}controlPr")
                keys = {control.get("shapeId", ""), settings.get("altText", "") if settings is not None else ""} - {""}
                start = settings.find(f"{_MAIN}anchor/{_MAIN}from") if settings is not None else None
                at = (int(start.findtext(f"{_XDR}row", "0")), int(start.findtext(f"{_XDR}col", "0"))) if start is not None else (0, 0)
                for key in keys:
                    ticked[key] = state
                    if at != (0, 0):
                        placed[key] = at
            for kind, drawing in links.values():
                if kind != "vmlDrawing" or drawing not in names:
                    continue
                for attributes, body in _VML_SHAPE.findall(archive.read(drawing).decode("utf-8", "replace")):
                    data = re.search(r'<x:ClientData\s+ObjectType="(\w+)"', body)
                    if not data or data.group(1).lower() not in _CONTROL_KINDS:
                        continue
                    named = re.search(r'\bID="([^"]*)"', attributes)
                    spid = re.search(r'o:spid="_x0000_s(\d+)"', attributes)
                    ids = [key for key in (named.group(1) if named else "", spid.group(1) if spid else "") if key]
                    tick = next((ticked[key] for key in ids if key in ticked), None)
                    if tick is None:
                        mark = re.search(r"<x:Checked>\s*(\d)\s*</x:Checked>", body)
                        tick = {"1": "Checked", "2": "Mixed"}.get(mark.group(1), "") if mark else ""
                    anchor = re.search(r"<x:Anchor>\s*([-\d,\s]+)</x:Anchor>", body)
                    if anchor:
                        numbers = [int(value) for value in anchor.group(1).split(",")]
                        at = (numbers[2], numbers[0])
                    else:
                        at = next((placed[key] for key in ids if key in placed), (0, 0))
                    box = re.search(r"<v:textbox[^>]*>(.*?)</v:textbox>", body, re.S)
                    found.append(
                        {
                            "sheet": sheet.get("name"),
                            "cell": cell_name(at[0] + 1, at[1] + 1),
                            "kind": _CONTROL_KINDS[data.group(1).lower()],
                            "ticked": {"Checked": "已勾", "Mixed": "半勾"}.get(tick, "未勾"),
                            "text": re.sub(r"<[^>]+>", "", box.group(1)).strip() if box else "",
                        }
                    )
    return found


# MuPDF shares native state within a process. Keep opening, reading and closing in the same critical section.
_pdf_lock = threading.Lock()
_VISION_USAGE_LOCK = threading.Lock()
_VISION_PHASE: ContextVar[str] = ContextVar("vision_phase", default="")


@contextmanager
def vision_phase(name: str) -> Iterator[None]:
    token = _VISION_PHASE.set(name)
    try:
        yield
    finally:
        _VISION_PHASE.reset(token)


@contextmanager
def _pdf(path: Path) -> Iterator[Any]:
    import fitz

    with _pdf_lock, fitz.open(path) as document:
        yield document


def _recover_open_pdf_tables(leaf: Any, existing_bboxes: list[tuple[float, float, float, float]]) -> list[dict[str, Any]]:
    """Recover ruled PDF tables with open outer borders or horizontal-rule-only bands that default find_tables skips."""
    import fitz

    def inside_existing(x0: float, y0: float, x1: float, y1: float) -> bool:
        return any(x0 >= bx0 - 4 and x1 <= bx1 + 4 and y0 >= by0 - 4 and y1 <= by1 + 4 for bx0, by0, bx1, by1 in existing_bboxes)

    def overlaps_existing(bbox: tuple[float, float, float, float]) -> bool:
        x0, y0, x1, y1 = bbox
        area = max(1.0, (x1 - x0) * (y1 - y0))
        for bx0, by0, bx1, by1 in existing_bboxes:
            ix = max(0.0, min(x1, bx1) - max(x0, bx0))
            iy = max(0.0, min(y1, by1) - max(y0, by0))
            if ix * iy >= 0.3 * area:
                return True
        return False

    horiz_raw: list[tuple[float, float, float]] = []
    vert_raw: list[tuple[float, float, float]] = []
    for drawing in leaf.get_drawings():
        for item in drawing.get("items", ()):
            op = item[0]
            if op == "l":
                p1, p2 = item[1] * leaf.rotation_matrix, item[2] * leaf.rotation_matrix
                if abs(p1.y - p2.y) <= 1.5 and abs(p2.x - p1.x) >= 24:
                    y, x0, x1 = (p1.y + p2.y) / 2, min(p1.x, p2.x), max(p1.x, p2.x)
                    if not inside_existing(x0, y, x1, y):
                        horiz_raw.append((y, x0, x1))
                elif abs(p1.x - p2.x) <= 1.5 and abs(p2.y - p1.y) >= 16:
                    x, y0, y1 = (p1.x + p2.x) / 2, min(p1.y, p2.y), max(p1.y, p2.y)
                    if not inside_existing(x, y0, x, y1):
                        vert_raw.append((x, y0, y1))
            elif op == "re":
                rect = item[1] * leaf.rotation_matrix
                if rect.width >= 24 and rect.height <= 3.5:
                    y = (rect.y0 + rect.y1) / 2
                    if not inside_existing(rect.x0, y, rect.x1, y):
                        horiz_raw.append((y, rect.x0, rect.x1))
                elif rect.height >= 16 and rect.width <= 3.5:
                    x = (rect.x0 + rect.x1) / 2
                    if not inside_existing(x, rect.y0, x, rect.y1):
                        vert_raw.append((x, rect.y0, rect.y1))
                elif rect.width >= 40 and 10 <= rect.height <= 90:
                    for y in (rect.y0, rect.y1):
                        if not inside_existing(rect.x0, y, rect.x1, y):
                            horiz_raw.append((y, rect.x0, rect.x1))
    if not horiz_raw:
        return []
    horiz_raw.sort(key=lambda seg: (seg[0], seg[1]))
    horiz: list[tuple[float, float, float]] = []
    for y, x0, x1 in horiz_raw:
        if horiz and abs(y - horiz[-1][0]) <= 3.0 and x0 <= horiz[-1][2] + 12 and x1 >= horiz[-1][1] - 12:
            py, px0, px1 = horiz[-1]
            horiz[-1] = ((py + y) / 2, min(px0, x0), max(px1, x1))
        else:
            horiz.append((y, x0, x1))
    bands: list[list[tuple[float, float, float]]] = []
    for seg in horiz:
        if not bands:
            bands.append([seg])
            continue
        py, px0, px1 = bands[-1][-1]
        y, x0, x1 = seg
        overlap = max(0.0, min(px1, x1) - max(px0, x0)) / max(1.0, min(px1 - px0, x1 - x0))
        bridged = any(min(px0, x0) - 6 <= vx <= max(px1, x1) + 6 and vy0 <= py + 4 and vy1 >= y - 4 for vx, vy0, vy1 in vert_raw)
        if bridged or (overlap >= 0.4 and y - py <= 120):
            bands[-1].append(seg)
        else:
            bands.append([seg])

    recovered: list[dict[str, Any]] = []
    words_cache: list[Any] | None = None
    for band in bands:
        bx0 = min(seg[1] for seg in band)
        bx1 = max(seg[2] for seg in band)
        by0 = min(seg[0] for seg in band)
        by1 = max(seg[0] for seg in band)
        bvert = [v for v in vert_raw if bx0 - 6 <= v[0] <= bx1 + 6 and v[2] >= by0 - 40 and v[1] <= by1 + 40]
        if len(band) < 2 and len(bvert) < 2:
            continue
        x0 = min([bx0, *(v[0] for v in bvert)])
        x1 = max([bx1, *(v[0] for v in bvert)])
        y0 = min([by0, *(v[1] for v in bvert)])
        y1 = max([by1, *(v[2] for v in bvert)])
        if x1 - x0 < 40 or y1 - y0 < 16:
            continue
        add: list[tuple[tuple[float, float], tuple[float, float]]] = [
            ((x0, y0), (x1, y0)),
            ((x0, y1), (x1, y1)),
            ((x0, y0), (x0, y1)),
            ((x1, y0), (x1, y1)),
        ]
        for y, hx0, hx1 in band:
            if (hx1 - hx0) >= 0.75 * (x1 - x0):
                add.append(((x0, y), (x1, y)))
            else:
                add.append(((hx0, y), (hx1, y)))
        for vx, vy0, vy1 in bvert:
            add.append(((vx, max(y0, vy0)), (vx, min(y1, vy1))))
        if not bvert and len(band) >= 3 and not leaf.rotation:
            ys = sorted({round(y0, 1), *(round(seg[0], 1) for seg in band), round(y1, 1)})
            row_ys: list[float] = []
            for y in ys:
                if not row_ys or y - row_ys[-1] > 3.0:
                    row_ys.append(y)
            if len(row_ys) >= 3:
                if words_cache is None:
                    words_cache = list(leaf.get_text("words", sort=True))
                bwords = [w for w in words_cache if x0 - 4 <= w[0] and w[2] <= x1 + 4 and row_ys[0] - 2 <= (w[1] + w[3]) / 2 <= row_ys[-1] + 2]
                spans_by_row: list[list[tuple[float, float]]] = []
                for idx in range(len(row_ys) - 1):
                    ry0, ry1 = row_ys[idx], row_ys[idx + 1]
                    rwords = sorted((w for w in bwords if ry0 <= (w[1] + w[3]) / 2 < ry1), key=lambda w: w[0])
                    spans: list[tuple[float, float]] = []
                    for w in rwords:
                        if spans and w[0] - spans[-1][1] <= 10:
                            spans[-1] = (spans[-1][0], max(spans[-1][1], w[2]))
                        else:
                            spans.append((w[0], w[2]))
                    if spans:
                        spans_by_row.append(spans)
                if len(spans_by_row) >= 2:
                    cols: list[tuple[float, float]] = []
                    for sx0, sx1 in sorted(s for row_s in spans_by_row for s in row_s):
                        if cols and sx0 <= cols[-1][1] + 6:
                            cols[-1] = (cols[-1][0], max(cols[-1][1], sx1))
                        else:
                            cols.append((sx0, sx1))
                    if len(cols) >= 2:
                        for left_col, right_col in zip(cols, cols[1:]):
                            vx = (left_col[1] + right_col[0]) / 2
                            add.append(((vx, row_ys[0]), (vx, row_ys[-1])))
        found_in_band = False
        for table in leaf.find_tables(clip=fitz.Rect(x0 - 2, y0 - 2, x1 + 2, y1 + 2), add_lines=add).tables:
            b = table.bbox
            bbox = (float(b[0]), float(b[1]), float(b[2]), float(b[3]))
            if overlaps_existing(bbox):
                continue
            rows = [[(cell or "").strip() for cell in row] for row in table.extract()]
            if len(rows) < 2 or not rows[0]:
                continue
            filled_rows = sum(1 for row in rows if any(row))
            filled_cols = sum(1 for col in range(len(rows[0])) if any(col < len(row) and row[col] for row in rows))
            ruled_continuation = len(band) >= 3 and len(bvert) >= 2 and filled_rows >= 2
            if (len(rows[0]) >= 2 and filled_rows >= 2 and filled_cols >= 2) or ruled_continuation:
                recovered.append({"bbox": bbox, "rows": rows, "cells": [list(row.cells) for row in table.rows]})
                existing_bboxes.append(bbox)
                found_in_band = True
        if not found_in_band and not leaf.rotation and len(band) >= 2 and len(bvert) >= 2 and not overlaps_existing((x0, y0, x1, y1)):
            has_left = any(abs(vx - x0) <= 6 for vx, _, _ in bvert)
            has_right = any(abs(vx - x1) <= 6 for vx, _, _ in bvert)
            full_rules = [y for y, hx0, hx1 in band if (hx1 - hx0) >= 0.75 * (x1 - x0)]
            if has_left and has_right and len(full_rules) >= 2:
                row_ys = []
                for y in sorted({round(y0, 1), *(round(y, 1) for y in full_rules), round(y1, 1)}):
                    if not row_ys or y - row_ys[-1] > 6.0:
                        row_ys.append(y)
                if len(row_ys) >= 3:
                    if words_cache is None:
                        words_cache = list(leaf.get_text("words", sort=True))
                    rows_1c: list[list[str]] = []
                    cells_1c: list[list[tuple[float, float, float, float]]] = []
                    for r_idx in range(len(row_ys) - 1):
                        ry0, ry1 = float(row_ys[r_idx]), float(row_ys[r_idx + 1])
                        r_words = [w[4] for w in words_cache if x0 - 4 <= (w[0] + w[2]) / 2 <= x1 + 4 and ry0 <= (w[1] + w[3]) / 2 < ry1]
                        rows_1c.append([" ".join(r_words).strip()])
                        cells_1c.append([(float(x0), ry0, float(x1), ry1)])
                    if sum(1 for r in rows_1c if r[0]) >= 2 and all(len(r[0]) <= 120 for r in rows_1c):
                        bbox = (float(x0), float(row_ys[0]), float(x1), float(row_ys[-1]))
                        recovered.append({"bbox": bbox, "rows": rows_1c, "cells": cells_1c})
                        existing_bboxes.append(bbox)
    return recovered


def _covered_text(page: Any) -> bool:
    """When paint may obscure text, use the composed page. Overlap alone never proves a redaction."""
    import fitz

    order = {origin: span["seqno"] for span in reversed(page.get_texttrace()) for _, _, origin, _ in span["chars"]}
    centers = []
    # Use ink height, not line height: a decimal point can be covered on its own.
    text = page.get_text("rawdict", flags=fitz.TEXTFLAGS_TEXT | fitz.TEXT_ACCURATE_BBOXES)
    for block in text["blocks"]:
        for line in block["lines"]:
            for span in line["spans"]:
                for char in span["chars"]:
                    if char["c"].isspace():
                        continue
                    if span["alpha"] == 0 or span["color"] == 0xFFFFFF:
                        return True
                    left, top, right, bottom = char["bbox"]
                    centers.append(((left + right) / 2, (top + bottom) / 2, order.get(char["origin"], -1), span["color"]))
    if not centers:
        return False
    # Search the narrow side of each mark. Dense grids have thousands of strokes.
    by_x = sorted(centers)
    by_y = sorted((y, x, seq, ink) for x, y, seq, ink in centers)

    def overlaps(seq: int, rect: tuple[float, ...], color: int | None = None) -> bool:
        x0, y0, x1, y1 = rect
        points = by_x
        if y1 - y0 < x1 - x0:
            points, x0, x1, y0, y1 = by_y, y0, y1, x0, x1
        # Text above a matching background can be just as invisible as text painted over.
        return any((i < seq or ink == color) and y0 < y < y1 for _, y, i, ink in points[bisect_left(points, (x0,)) : bisect_left(points, (x1,))])

    def covers_ink(seq: int, points: tuple[Any, ...], color: int | None, width: float = 0) -> bool:
        xs, ys = zip(*points, strict=True)
        r = width / 2
        return overlaps(seq, (min(xs) - r, min(ys) - r, max(xs) + r, max(ys) + r), color)

    def rgb(values: tuple[float, ...] | None) -> int | None:
        return int.from_bytes(round(c * 255) for c in values) if values else None

    for path in page.get_cdrawings():
        # A shared drawing operation can paint several disjoint masks or grid lines.
        items = path["items"]
        seq, fill, pen = path["seqno"], path.get("fill_opacity"), path.get("stroke_opacity")
        background, stroke = rgb(path.get("fill")), rgb(path.get("color"))
        start = 0
        for index, item in enumerate(items):
            if item[0] not in ("l", "c"):
                # Check the ink along each edge. A frame's interior can be perfectly readable.
                tl, tr, bl, br = fitz.Rect(item[1]).quad if item[0] == "re" else item[1]
                corners = tl, tr, br, bl, tl
                if (fill and covers_ink(seq, corners, background)) or (pen and any(covers_ink(seq, edge, stroke, path["width"]) for edge in pairwise(corners))):
                    return True
                start = index + 1
                continue
            if pen and covers_ink(seq, item[1:], stroke, path["width"]):
                return True
            if fill and (index + 1 == len(items) or item[-1] != items[index + 1][1]):
                if covers_ink(seq, tuple(point for step in items[start : index + 1] for point in step[1:]), background):
                    return True
                start = index + 1
    # A picture with a transparent border can still be opaque over the text.
    return any(kind == "fill-image" and overlaps(i, box) for i, (kind, box) in enumerate(page.get_bboxlog()))


class Original:
    """One frozen original. ``scratch`` holds what is derived from it; the original is never written."""

    def __init__(self, path: Path | str, scratch: Path | str = "scratch", *, include_ocr: bool = True) -> None:
        self.include_ocr = include_ocr
        self.path = Path(path)
        if not self.path.is_file():
            raise Unreadable(f"没有这份文件：{path}")
        self.suffix = self.path.suffix.lower()
        self.scratch = Path(scratch) / ".derived" / self.path.name
        self._page_text: dict[int, str] = {}
        self._tables: dict[int, list[dict[str, Any]]] = {}
        self._pictures: dict[int, list[dict[str, Any]]] = {}
        self._sheet_pages: dict[tuple[str, str], tuple[Path, int]] = {}

    @cached_property
    def sha256(self) -> str:
        with self.path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    def native_locator(self, where: str, clip: str | None = None) -> dict[str, Any] | None:
        """Shared wire coordinates for independently verified citations. Never pass off a rendered page as a native one."""
        head, _, rest = where.partition(":")
        if self.suffix in SPREADSHEETS and head not in {"image", "find"} and "!" in where:
            sheet, _, cells = where.rpartition("!")
            if cells == "*":
                book_sheet = self.sheet(sheet)
                r1, c1, r2, c2 = 1, 1, book_sheet.rows, book_sheet.columns
            else:
                r1, c1, r2, c2 = parse_range(cells)
            if min(r2, c2) < 1:
                return None
            start, end = cell_name(r1, c1), cell_name(r2, c2)
            return {"kind": "xlsx_cell", "sheet": sheet, "cell": start} if start == end else {"kind": "xlsx_range", "sheet": sheet, "start": start, "end": end}
        if self.suffix == ".docx":
            if head == "paragraph" and rest.isdigit():
                return {"kind": "docx_paragraph", "paragraph": int(rest)}
            if head == "table" and re.fullmatch(r"\d+:\d+:\d+", rest):
                table, row, column = map(int, rest.split(":"))
                return {"kind": "docx_cell", "table": table, "row": row, "column": column}
        if self.suffix == ".pdf" and head == "page" and rest.isdigit():
            page = int(rest)
            locator: dict[str, Any] = {"kind": "pdf_page", "page": page}
            if region := parse_clip(clip):
                box = self.page_rect(page)
                locator["region"] = [box.x0 + region[0] * box.width, box.y0 + region[1] * box.height, box.x0 + region[2] * box.width, box.y0 + region[3] * box.height]
            return locator
        if head == "image" and self.suffix == ".pdf":
            for image in self.drawings[0]:
                if image["name"] == rest:
                    return {"kind": "pdf_page", "page": image["page"], "region": list(image["rect"])}
        return None

    # Spreadsheets

    @cached_property
    def sheets(self) -> list[Sheet]:
        if self.suffix not in SPREADSHEETS:
            raise Unreadable(f"{self.path.name} 不是表格文件")
        # Every look is its own process, and a workbook of dozens of sheets takes seconds to parse:
        # the parsed cells are kept beside the other derived files, for this original as it is now.
        stat = self.path.stat()
        kept = self.scratch / f"cells-text-{stat.st_size}-{stat.st_mtime_ns}.pickle"
        try:
            with kept.open("rb") as stream:
                return list(pickle.load(stream))
        except (OSError, pickle.PickleError, EOFError, AttributeError, ValueError):
            pass
        try:
            sheets = _xls_sheets(self.path) if self.suffix == ".xls" else _xlsx_sheets(self.path)
        except Unreadable:
            raise
        except Exception as error:
            raise Unreadable(f"表格打不开：{self.path.name}（{type(error).__name__}）") from None
        try:
            self.scratch.mkdir(parents=True, exist_ok=True)
            with _publish(kept) as part, part.open("wb") as stream:
                pickle.dump(sheets, stream, protocol=pickle.HIGHEST_PROTOCOL)
        except (OSError, pickle.PickleError, TypeError):
            pass
        return sheets

    def sheet(self, name: str) -> Sheet:
        for sheet in self.sheets:
            if sheet.name == name:
                return sheet
        raise Unreadable(f"{self.path.name} 没有工作表「{name}」；有：{'、'.join(sheet.name for sheet in self.sheets)}")

    # Word

    @cached_property
    def _document(self) -> Any:
        import docx

        if self.suffix not in WORD:
            raise Unreadable(f"{self.path.name} 不是 Word 文件")
        return docx.Document(str(convert(self.path, "docx", self.scratch) if self.suffix == ".doc" else self.path))

    @cached_property
    def paragraphs(self) -> list[str]:
        return [paragraph.text for paragraph in self._document.paragraphs]

    @cached_property
    def tables(self) -> list[list[list[str]]]:
        return [[[cell.text for cell in row.cells] for row in table.rows] for table in self._document.tables]

    # Pages

    @cached_property
    def _pdf_path(self) -> Path:
        if self.suffix == ".pdf":
            return self.path
        if self.suffix in IMAGES:
            raise Unreadable(f"{self.path.name} 是图片，没有页")
        return convert(self.path, "pdf", self.scratch)

    @cached_property
    def pages(self) -> int:
        if self.suffix in IMAGES:
            return 1
        with _pdf(self._pdf_path) as document:
            return len(document)

    def page_rect(self, page: int) -> Any:
        with _pdf(self._pdf_path) as document:
            return document[page - 1].rect

    def page_text(self, page: int) -> str:
        import fitz

        if not 1 <= page <= self.pages:
            raise Unreadable(f"{self.path.name} 没有第 {page} 页（共 {self.pages} 页）")
        if self.suffix in IMAGES:
            return ""
        if page not in self._page_text:
            with _pdf(self._pdf_path) as document:
                leaf = document[page - 1]
                # An invisible OCR overlay can disagree with the scan or omit entire tables.
                # Keep mixed pages on the image path too, so a visible title cannot hide the scan.
                self._page_text[page] = "" if _covered_text(leaf) else leaf.get_text(flags=fitz.TEXTFLAGS_TEXT)
        return self._page_text[page]

    def page_tables(self, page: int) -> list[dict[str, Any]]:
        """The ruled tables of a PDF page: rows of cell texts, with each cell's rectangle (None where merged away)."""
        if self.suffix != ".pdf" or not self.page_text(page).strip():
            return []
        if page not in self._tables:
            found: list[dict[str, Any]] = []
            try:
                with _pdf(self._pdf_path) as document:
                    leaf = document[page - 1]
                    for table in leaf.find_tables().tables:
                        b = table.bbox
                        found.append(
                            {
                                "bbox": (float(b[0]), float(b[1]), float(b[2]), float(b[3])),
                                "rows": [[(cell or "").strip() for cell in row] for row in table.extract()],
                                "cells": [list(row.cells) for row in table.rows],
                            }
                        )
                    found.extend(_recover_open_pdf_tables(leaf, [item["bbox"] for item in found]))
                    found.sort(key=lambda item: (item["bbox"][1], item["bbox"][0]))
            except Exception:
                # Table finding is a reading aid: a page it cannot analyse is still read as text.
                found = []
            self._tables[page] = found
        return self._tables[page]

    def spanning_cells(self, page: int, table: dict[str, Any]) -> dict[int, dict[int, str]]:
        """Show which printed words line up with each row in a tall cell. Never split its original quotation."""

        rows = table["cells"]
        tops = [min(rect[1] for rect in row if rect) for row in rows]
        spans: dict[int, dict[int, str]] = {}
        words = None
        for i, row in enumerate(rows):
            for j, rect in enumerate(row):
                if not rect or not table["rows"][i][j]:
                    continue
                left, top, right, bottom = rect
                stop = bisect_left(tops, bottom, i + 1)
                if stop == i + 1:
                    continue
                if words is None:
                    with _pdf(self._pdf_path) as document:
                        sheet = document[page - 1]
                        words = [((x0 + x1) / 2, (y0 + y1) / 2, text) for x0, y0, x1, y1, text, *_ in sheet.get_text("words", sort=True)] if not sheet.rotation else []
                inside = [(y, text) for x, y, text in words if left <= x < right and top <= y < bottom]
                for r in range(i, stop):
                    end = tops[r + 1] if r + 1 < stop else bottom
                    here = " ".join(text for y, text in inside if tops[r] <= y < end)
                    hint = f"同行印字 {here}" if here else "须看原图"
                    spans.setdefault(r + 1, {})[j + 1] = f"〔跨行{i + 1}–{stop}，{hint}〕"
        return spans

    def page_pictures(self, page: int) -> list[dict[str, Any]]:
        """Every picture placed on a PDF page, top to bottom: name, rectangle, and the table cell it sits in."""
        if self.suffix != ".pdf":
            return []
        if page not in self._pictures:
            with _pdf(self._pdf_path) as document:
                sheet = document[page - 1]
                # Rounded positions keep existing image IDs stable. Measurements use the unrounded placement.
                placed: dict[tuple[float, float, float, float], set[tuple[float, float, int, int]]] = {}
                for image in sheet.get_images(full=True):
                    try:
                        rects = sheet.get_image_rects(image[0])
                    except Exception:
                        continue
                    for rect in rects:
                        # get_image_rects returns unrotated coordinates. Rendering and
                        # find_tables both use the visible page's coordinate system.
                        rect = rect * sheet.rotation_matrix
                        if rect.width > 0 and rect.height > 0:
                            key = (round(rect.y0, 1), round(rect.x0, 1), round(rect.y1, 1), round(rect.x1, 1))
                            placed.setdefault(key, set()).add((rect.width, rect.height, image[2], image[3]))
            found = []
            for number, ((y0, x0, y1, x1), sizes) in enumerate(sorted(placed.items()), 1):
                at = None
                middle = ((x0 + x1) / 2, (y0 + y1) / 2)
                for index, table in enumerate(self.page_tables(page), 1):
                    for row, cells in enumerate(table["cells"], 1):
                        for column, box in enumerate(cells, 1):
                            if box and box[0] <= middle[0] <= box[2] and box[1] <= middle[1] <= box[3]:
                                at = (index, row, column)
                found.append({"name": f"p{page}-{number}", "page": page, "rect": (x0, y0, x1, y1), "cell": at, "sheet": None, "sizes": sorted(sizes)})
            self._pictures[page] = found
        return self._pictures[page]

    def page_outside(self, page: int) -> str:
        """The text of a PDF page that lies outside its tables."""
        import fitz

        if not self.page_text(page).strip():
            return ""
        boxes = [table["bbox"] for table in self.page_tables(page)]
        kept = []
        with _pdf(self._pdf_path) as document:
            leaf = document[page - 1]
            for block in leaf.get_text("blocks"):
                x, y = fitz.Point((block[0] + block[2]) / 2, (block[1] + block[3]) / 2) * leaf.rotation_matrix
                if block[6] == 0 and not any(box[0] <= x <= box[2] and box[1] <= y <= box[3] for box in boxes):
                    kept.append(str(block[4]).strip())
        return "\n".join(text for text in kept if text)

    def transcription(self, page: int) -> str | None:
        """What the vision model read on a page, when that reading was already made. Never asks the model."""
        if not self.include_ocr:
            return None
        return _reading(self.scratch / f"page-{page}-200.png")

    def sheet_pages(self, sheet: str, area: str | None = None) -> tuple[Path, int]:
        """One worksheet as printed pages of its own; with ``area``, that cell range alone on a single page."""
        if self.suffix not in SPREADSHEETS:
            raise Unreadable(f"{self.path.name} 不是表格文件，没有工作表；按页看用 --page")
        key = (sheet, area or "")
        if key not in self._sheet_pages:
            self.sheet(sheet)
            if area:
                r1, c1, r2, c2 = parse_range(area)
                if (r2 - r1 + 1) * (c2 - c1 + 1) > 40000:
                    raise Unreadable("区域太大，一页上看不清；缩小到要看的那几行几列")
            self.scratch.mkdir(parents=True, exist_ok=True)
            stem = "sheet-" + hashlib.sha1("\0".join(key).encode()).hexdigest()[:12]
            if not (self.scratch / f"{stem}.pdf").is_file():
                copy = self.scratch / f"{stem}.xlsx"
                try:
                    _print_copy(self._package, sheet, area, copy)
                except (KeyError, zipfile.BadZipFile, ET.ParseError):
                    raise Unreadable(f"{self.path.name} 的工作表「{sheet}」画不出来；用 look render --page 看整本的排版页") from None
                convert(copy, "pdf", self.scratch)
                copy.unlink(missing_ok=True)
            path = self.scratch / f"{stem}.pdf"
            with _pdf(path) as document:
                self._sheet_pages[key] = (path, len(document))
        return self._sheet_pages[key]

    def render(
        self, page: int = 1, dpi: int = 110, clip: tuple[float, float, float, float] | None = None, grid: bool = False, sheet: str | None = None, area: str | None = None, rotate: int = 0
    ) -> Path:
        """A page as a picture. ``clip`` is left, top, right, bottom as fractions of the page, to look closer.

        ``grid`` draws ten columns A–J and ten rows 1–10 over the picture, so a place can be named and clipped.
        ``sheet`` takes the pages of that worksheet alone; with ``area`` the page is that cell range.
        """
        import fitz
        from PIL import Image, ImageChops, ImageDraw, ImageFont

        path, count = self.sheet_pages(sheet, area) if sheet else (None, self.pages)
        if not 1 <= page <= count:
            raise Unreadable(f"{self.path.name}{'「' + sheet + '」' if sheet else ''} 没有第 {page} 页（共 {count} 页）")
        if clip and not (0 <= clip[0] < clip[2] <= 1 and 0 <= clip[1] < clip[3] <= 1):
            raise Unreadable("clip 是 左,上,右,下 四个 0 到 1 之间的比例，例如 0,0,0.5,0.3")
        self.scratch.mkdir(parents=True, exist_ok=True)
        label = f"page-{page}-{dpi}" + ("-" + "-".join(map(str, clip)) if clip else "") + ("-grid" if grid else "") + (f"-cw{rotate}" if rotate else "")
        if sheet:
            label = "sheet-" + hashlib.sha1(f"{sheet}\0{area or ''}".encode()).hexdigest()[:12] + "-" + label
        out = self.scratch / f"{label}.png"
        if self.suffix in IMAGES:
            image = _visible_image(Image.open(self.path))
            if clip:
                image = image.crop((int(clip[0] * image.width), int(clip[1] * image.height), int(clip[2] * image.width), int(clip[3] * image.height)))
        else:
            with _pdf(path or self._pdf_path) as document:
                leaf = document[page - 1]
                box = leaf.rect
                if area:
                    # A range seldom fills its page: keep the part that has ink, so the range fills the picture.
                    probe = Image.open(io.BytesIO(leaf.get_pixmap(dpi=36).tobytes("png"))).convert("RGB")
                    inked = ImageChops.difference(probe, Image.new("RGB", probe.size, (255, 255, 255))).getbbox()
                    if inked:
                        across, down = box.width / probe.width, box.height / probe.height
                        box = fitz.Rect(max(box.x0, inked[0] * across - 6), max(box.y0, inked[1] * down - 6), min(box.x1, inked[2] * across + 6), min(box.y1, inked[3] * down + 6))
                if clip:
                    box = fitz.Rect(box.x0 + clip[0] * box.width, box.y0 + clip[1] * box.height, box.x0 + clip[2] * box.width, box.y0 + clip[3] * box.height)
                pixels = leaf.get_pixmap(dpi=dpi, clip=box)
                image = Image.open(io.BytesIO(pixels.tobytes("png"))).convert("RGB")
        image.thumbnail((MAX_PIXELS, MAX_PIXELS))
        if grid:
            pen = ImageDraw.Draw(image)
            font = ImageFont.load_default(size=max(14, image.width // 70))
            for step in range(1, 10):
                pen.line([(image.width * step // 10, 0), (image.width * step // 10, image.height)], fill=(220, 0, 0), width=1)
                pen.line([(0, image.height * step // 10), (image.width, image.height * step // 10)], fill=(220, 0, 0), width=1)
            for step in range(10):
                pen.text((image.width * step // 10 + 4, 2), chr(65 + step), fill=(220, 0, 0), font=font)
                pen.text((2, image.height * step // 10 + 4), str(step + 1), fill=(220, 0, 0), font=font)
        if rotate:
            image = image.rotate(-rotate, expand=True)
        _save(image, out)
        return out

    # Embedded pictures and drawn shapes

    @cached_property
    def _package(self) -> Path:
        """The zip package that holds this original's embedded pictures."""
        if self.suffix == ".xls":
            return convert(self.path, "xlsx", self.scratch)
        if self.suffix == ".doc":
            return convert(self.path, "docx", self.scratch)
        if self.suffix in {".xlsx", ".xlsm", ".docx"}:
            return self.path
        raise Unreadable(f"{self.path.name} 没有可列出的内嵌图片；整页请用 render")

    @cached_property
    def drawings(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if self.suffix == ".pdf":
            return [item for page in range(1, self.pages + 1) for item in self.page_pictures(page)], []
        if self._package.suffix.lower() == ".docx":
            with zipfile.ZipFile(self._package) as archive:
                return [{"name": name, "sheet": None, "cell": None} for name in archive.namelist() if "/media/" in name and not name.endswith("/")], []
        return _workbook_drawings(self._package)

    @cached_property
    def controls(self) -> list[dict[str, Any]]:
        """Check boxes and option buttons of a workbook, with their sheet, cell and tick."""
        if self.suffix not in SPREADSHEETS:
            return []
        try:
            return _workbook_controls(self._package)
        except (KeyError, zipfile.BadZipFile, ET.ParseError):
            return []

    @cached_property
    def cell_objects(self) -> list[dict[str, Any]]:
        pictures, shapes = self.drawings
        items = [*pictures, *(shape for shape in shapes if shape["kind"] == "图形"), *({**c, "control": True} for c in self.controls)]
        return [item for item in items if item.get("cell")]

    def drawing_in(self, sheet: Sheet, top: int, left: int, bottom: int, right: int) -> str | None:
        """An overlapping drawing requires a visual check, including the full span of a merged cell."""
        if not self.cell_objects:
            return None
        areas = [(top, left, bottom, right)]
        areas.extend(b for b in sheet.merged if b[0] <= bottom and b[2] >= top and b[1] <= right and b[3] >= left)
        for item in self.cell_objects:
            if item.get("sheet") != sheet.name:
                continue
            address = str(item.get("range") or item["cell"])
            r1, c1, r2, c2 = parse_range(address)
            if any(r1 <= last and r2 >= first and c1 <= end and c2 >= start for first, start, last, end in areas):
                return address
        return None

    def blank_cell(self, sheet: Sheet, row: int, column: int) -> bool:
        anchor = sheet.anchor(row, column)
        return anchor == (row, column) and not sheet.occupied(anchor) and not self.drawing_in(sheet, row, column, row, column)

    def picture_name(self, name: str) -> str:
        """The full name of an embedded picture; a bare file name is enough when only one picture has it."""
        known = list(dict.fromkeys(item["name"] for item in self.drawings[0]))
        if name in known:
            return name
        same = [full for full in known if full.rsplit("/", 1)[-1] == name]
        if len(same) != 1:
            listed = "、".join(known[:12]) + (" 等" if len(known) > 12 else "")
            raise Unreadable(f"{self.path.name} 没有内嵌图片 {name}；有：{listed or '（没有图片）'}。名称照 look pictures 列出的写")
        return same[0]

    def picture(self, name: str) -> Path:
        """An embedded picture as PNG; EMF and WMF are drawn by LibreOffice first."""
        from PIL import Image

        name = self.picture_name(name)
        placed = {item["name"]: item for item in self.drawings[0]}
        self.scratch.mkdir(parents=True, exist_ok=True)
        out = self.scratch / (name.replace("/", "_").rsplit(".", 1)[0] + ".png")
        if out.is_file():
            return out
        if self.suffix == ".pdf":
            import fitz

            # Drawn from the page, so masks, rotation and what is written over the picture come out as printed.
            x0, y0, x1, y1 = placed[name]["rect"]
            zoom = min(10.0, max(2.0, 700 / max(x1 - x0, y1 - y0)))
            with _pdf(self._pdf_path) as document:
                pixels = document[placed[name]["page"] - 1].get_pixmap(matrix=fitz.Matrix(zoom, zoom), clip=fitz.Rect(x0 - 2, y0 - 2, x1 + 2, y1 + 2))
                _save(Image.open(io.BytesIO(pixels.tobytes("png"))).convert("RGB"), out)
            return out
        with zipfile.ZipFile(self._package) as archive:
            content = archive.read(name)
        if name.lower().endswith((".emf", ".wmf")):
            raw = self.scratch / name.replace("/", "_")
            raw.write_bytes(content)
            drawn = convert(raw, "png", self.scratch)
            with Image.open(drawn) as made:
                if min(made.size) < SMALLEST or max(made.size) > MAX_PIXELS:
                    _save(_visible_image(made), drawn)
            return drawn
        _save(_visible_image(Image.open(io.BytesIO(content))), out)
        return out

    def picture_reading(self, name: str) -> str | None:
        """What the vision model read in an embedded picture, when that reading was already made."""
        if not self.include_ocr:
            return None
        return _reading(self.scratch / (name.replace("/", "_").rsplit(".", 1)[0] + ".png"))

    def warm(self, vision: Executor | None, limit: int = 60) -> dict[str, int]:
        """Make once what every auditor of the batch would otherwise make again: conversions, page tables,
        and the vision model's reading of scanned pages and embedded pictures."""
        made = {"pages": 0, "pictures": 0, "transcriptions": 0}
        wanted: list[Path] = []
        try:
            if self.suffix in SPREADSHEETS | WORD:
                pictures = self.drawings[0]
            elif self.suffix in IMAGES:
                pictures = []
                wanted.append(self.render(1, 200))
            else:
                # A scan can be tiled into dozens of embedded images. Read the composed page
                # once, leaving individual tiles and close-ups to the auditor on demand.
                pictures = [item for item in self.drawings[0] if self.page_text(item["page"]).strip()]
                for page in range(1, self.pages + 1):
                    self.page_tables(page)
                    made["pages"] += 1
                    if not self.page_text(page).strip():
                        wanted.append(self.render(page, 200))
            for item in pictures[:limit]:
                if "rect" in item and max(item["rect"][2] - item["rect"][0], item["rect"][3] - item["rect"][1]) < 9:
                    continue
                try:
                    wanted.append(self.picture(item["name"]))
                    made["pictures"] += 1
                except Unreadable:
                    continue
        except Unreadable:
            return made
        if vision is not None and wanted:

            def one(picture: Path) -> int:
                try:
                    with vision_phase("prepare"):
                        return 1 if transcribe(picture) else 0
                except Unreadable:
                    return 0

            # Several drawing anchors can point at the same embedded picture. Keep the anchors, read the picture once.
            made["transcriptions"] = sum(vision.map(one, dict.fromkeys(wanted)))
        return made

    # Citations

    def text_at(self, where: str) -> str | None:
        """The text at a location, or None when the location exists but carries no text (a scan, a picture).

        Raises Unreadable when the location does not exist in this original.
        """
        where = where.strip()
        kind, _, rest = where.partition(":")
        if kind == "page" and rest.isdigit():
            text = self.page_text(int(rest)).strip()
            # A cell read from the page's table is the same text in table order: either reading may be quoted.
            by_cell = "\n".join(cell for table in self.page_tables(int(rest)) for row in table["rows"] for cell in row if cell)
            return f"{text}\n{by_cell}" if text else None
        if kind == "paragraph" and rest.isdigit():
            if not 1 <= int(rest) <= len(self.paragraphs):
                raise Unreadable(f"{self.path.name} 没有第 {rest} 段（共 {len(self.paragraphs)} 段）")
            return self.paragraphs[int(rest) - 1]
        if kind == "table" and re.fullmatch(r"\d+:\d+:\d+", rest):
            table, row, column = (int(part) for part in rest.split(":"))
            try:
                if min(table, row, column) < 1:
                    raise IndexError
                return self.tables[table - 1][row - 1][column - 1]
            except IndexError:
                raise Unreadable(f"{self.path.name} 没有表 {table} 第 {row} 行第 {column} 列") from None
        if kind == "image":
            if self.suffix in IMAGES and not rest:
                return None
            self.picture(rest)
            return None
        if "!" in where:
            name, _, area = where.rpartition("!")
            sheet = self.sheet(name)
            r1, c1, r2, c2 = parse_range(area)
            if (r2 - r1 + 1) * (c2 - c1 + 1) > 20000:
                raise Unreadable("引用的区域太大；请引用具体的单元格或较小的区域")
            cells = dict.fromkeys(sheet.anchor(row, column) for row in range(r1, r2 + 1) for column in range(c1, c2 + 1))
            # A check box placed on a cell reads as look cells shows it there, so its tick can be quoted from that cell.
            ticks = [
                f"〔{control['kind']}：{control['ticked']}{'，' + ' '.join(control['text'].split()) if control['text'] else ''}〕"
                for control in self.controls
                if control["sheet"] == sheet.name and r1 <= parse_range(control["cell"])[0] <= r2 and c1 <= parse_range(control["cell"])[1] <= c2
            ]
            text = "\n".join([*(shown(sheet.values.get(cell)) for cell in cells), *ticks])
            return None if not text.strip() and sheet.rich_cells.intersection(cells) else text
        raise Unreadable(f"位置写法不对：{where}（应如 工作表名!B7、page:3、paragraph:12、table:1:3:2、image:名称）")


@contextmanager
def _publish(out: Path) -> Iterator[Path]:
    """Each parallel reader writes a private file before replacing the shared result."""
    with tempfile.NamedTemporaryFile(dir=out.parent, suffix=out.suffix, delete=False) as stream:
        part = Path(stream.name)
    try:
        yield part
        os.replace(part, out)
    finally:
        part.unlink(missing_ok=True)


def _visible_image(image: Any) -> Any:
    """Composite before removing alpha so transparent pixels stay hidden."""
    from PIL import Image

    if "A" not in image.getbands() and "transparency" not in image.info:
        return image.convert("RGB")
    page = Image.new("RGB", image.size, "white")
    rgba = image.convert("RGBA")
    page.paste(rgba, mask=rgba.getchannel("A"))
    return page


def _save(image: Any, out: Path) -> None:
    """Write a derived picture whole: several auditors share the derived files.

    A picture a few pixels across (a checkbox, a tick) is enlarged: the model refuses pictures that
    small, and one refused picture ends the auditor's whole session.
    """
    if 0 < min(image.size) < SMALLEST:
        factor = -(-SMALLEST // min(image.size))
        image = image.resize((image.width * factor, image.height * factor))
    image.thumbnail((MAX_PIXELS, MAX_PIXELS))
    with _publish(out) as part:
        image.save(part)


_TRANSCRIPTION = "逐字转写图中能看清的全部文字，保持原有行序和表格的行列关系。看不清的字写成□，不要补全、纠正或猜测。"


def _cached(picture: Path, prompt: str, image: bytes | None = None) -> Path:
    """Names can differ for identical crops. Both the reading and its pending state belong to this original."""
    base, model, effort = (os.environ.get(f"PPAP_MODEL_VISION_{name}", "") for name in ("BASE_URL", "MODEL", "REASONING_EFFORT"))
    key = hashlib.sha1(json.dumps([base.rstrip("/"), model, effort, prompt]).encode())
    key.update(image if image is not None else picture.read_bytes())
    return picture.with_name(f"vision.output.{key.hexdigest()}.txt")


def _reading(picture: Path) -> str | None:
    try:
        return _cached(picture, _TRANSCRIPTION).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


class _Unconfirmed(Unreadable):
    """The request could have reached the service without returning a terminal response."""


def transcribe(picture: Path, ask: str = "") -> str:
    """Ask the vision model to transcribe a picture. A transcription is a reading aid, not the original's text.

    The same picture and question are asked once: the answer is kept beside the picture.
    """
    prompt = ask or _TRANSCRIPTION
    image = picture.read_bytes()
    kept = _cached(picture, prompt, image)
    if kept.is_file():
        return kept.read_text(encoding="utf-8")

    base, key, model = (os.environ.get(f"PPAP_MODEL_VISION_{name}", "") for name in ("BASE_URL", "API_KEY", "MODEL"))
    if not (base and key and model):
        raise Unreadable("没有配置视觉模型，不能转写；请直接查看图片")
    pending = kept.with_suffix(".pending")
    try:
        pending.touch(exist_ok=False)
    except FileExistsError:
        raise Unreadable("同一转写正在执行或结果未明，请直接查看原图") from None
    try:
        if kept.is_file():
            text = kept.read_text(encoding="utf-8")
        else:
            text = _transcribe(image, prompt, base, model, os.environ.get("PPAP_MODEL_VISION_REASONING_EFFORT", ""))
            with _publish(kept) as part:
                part.write_text(text, encoding="utf-8")
    except _Unconfirmed:
        raise
    except Unreadable:
        pending.unlink()
        raise
    pending.unlink()
    return text


def _vision_events(lines: Iterator[str]) -> Iterator[tuple[str, str]]:
    """Only a blank line commits an SSE event, including its final data line."""
    name = ""
    data: list[str] = []
    for line in lines:
        if not line:
            if data:
                yield name, "\n".join(data)
            name, data = "", []
            continue
        field, _, value = line.partition(":")
        if field == "event":
            name = value.strip()
        elif field == "data":
            data.append(value.removeprefix(" "))
    if data or name:
        raise _Unconfirmed("视觉响应在事件结束前中断，请直接查看图片")


def _vision_response(response: Any, usage: dict[str, Any]) -> dict[str, Any]:
    """A later conflict invalidates the reading but cannot erase a received usage receipt."""
    terminal: dict[str, Any] | None = None

    def accept(body: Any, kind: str = "") -> dict[str, Any]:
        if not isinstance(body, dict) or body.get("status") not in ("completed", "incomplete", "failed") or (kind and kind != "response." + body["status"]):
            raise _Unconfirmed("视觉响应没有一致的终态，请直接查看图片")
        if terminal is not None and body != terminal:
            raise _Unconfirmed("视觉响应的终态互相冲突，请直接查看图片")
        if isinstance(body.get("usage"), dict):
            usage.update(body["usage"])
        return body

    if "application/json" in response.headers.get("content-type", "").lower():
        response.read()
        return accept(response.json())
    for label, data in _vision_events(response.iter_lines()):
        if data.strip() == "[DONE]":
            break
        event = json.loads(data)
        kind = event.get("type") if isinstance(event, dict) else None
        if not isinstance(kind, str) or not kind or kind == "error" or (label and label != kind):
            raise _Unconfirmed("视觉响应事件缺失或相互矛盾，请直接查看图片")
        if kind in ("response.completed", "response.incomplete", "response.failed"):
            terminal = accept(event.get("response"), kind)
        elif terminal is not None:
            raise _Unconfirmed("终态后仍收到视觉响应内容，请直接查看图片")
    if terminal is None:
        raise _Unconfirmed("视觉模型未返回完整结果，请直接查看图片")
    return terminal


def _transcribe(image: bytes, prompt: str, base: str, model: str, effort: str) -> str:
    import httpx

    key = os.environ["PPAP_MODEL_VISION_API_KEY"]
    encoded = base64.b64encode(image).decode("ascii")
    request: dict[str, Any] = {
        "model": model,
        "stream": True,
        "store": False,
        "input": [{"role": "user", "content": [{"type": "input_text", "text": prompt}, {"type": "input_image", "image_url": f"data:image/png;base64,{encoded}", "detail": "high"}]}],
        # The response budget includes reasoning before the actual transcription.
        "max_output_tokens": 32768,
    }
    if effort:
        request["reasoning"] = {"effort": effort}
    usage: dict[str, Any] = {}
    status: int | None = None
    outcome = "no_response"
    error_type = ""
    started = monotonic()
    try:
        with httpx.stream("POST", f"{base.rstrip('/')}/responses", json=request, headers={"Authorization": f"Bearer {key}"}, timeout=360) as response:
            status = response.status_code
            outcome = "http_error"
            response.raise_for_status()
            outcome = "no_terminal_event"
            result = _vision_response(response, usage)
        outcome = result["status"]
        if outcome != "completed":
            raise Unreadable("视觉模型未完成转写；请直接查看图片")
        output = result.get("output", [])
        text = "".join(part.get("text", "") for item in output if item.get("type") == "message" for part in item.get("content") or [] if part.get("type") == "output_text").strip()
        if not text:
            outcome = "empty_text"
            raise Unreadable("视觉模型未返回转写正文，请直接查看图片")
        return text
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as error:
        error_type = type(error).__name__
        if isinstance(error, httpx.PoolTimeout):
            outcome = "queue_expired"
        elif isinstance(error, (httpx.ConnectTimeout, httpx.ConnectError, httpx.InvalidURL, httpx.UnsupportedProtocol, httpx.ProxyError)):
            outcome = "connect_failed"
        problem = _Unconfirmed if outcome in ("no_response", "no_terminal_event") or status == 408 or (status is not None and status >= 500) else Unreadable
        raise problem(f"转写失败（{error_type}），请直接查看图片") from None
    finally:
        # One receipt per network attempt, including incomplete answers. Cache hits never enter this function.
        if path := os.environ.get("AUDIT_VISION_USAGE"):
            counts: dict[str, Any] = {
                "model": model,
                "http_status": status,
                "outcome": outcome,
                "elapsed_ms": round((monotonic() - started) * 1000),
                **({"error_type": error_type} if error_type else {}),
                **({"reasoning_effort": effort} if effort else {}),
                "input_tokens": usage.get("input_tokens"),
                "cached_tokens": (usage.get("input_tokens_details") or {}).get("cached_tokens", 0),
                "output_tokens": usage.get("output_tokens"),
                "reasoning_tokens": (usage.get("output_tokens_details") or {}).get("reasoning_tokens"),
            }
            if phase := (_VISION_PHASE.get() or os.environ.get("AUDIT_PHASE")):
                counts["phase"] = phase
            target = Path(path)
            with _VISION_USAGE_LOCK:
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(counts) + "\n")
