"""Read-only, bounded, coordinate-accurate original inspector for Deep review (`python -m agent.look`).

Every reading uses the same underlying loaders as host verification (`load_excel_workbook`,
`printed_text`, `xlsx_pictures`, `xls_pictures`, `python-docx`), stays within a fixed character
budget, and states explicitly what remains unshown or unsearchable.
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import posixpath
import re
import sys
import warnings
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import docx
import fitz
import openpyxl
from documents.excel import load_excel_workbook
from documents.excel.pictures import xls_pictures, xlsx_pictures
from documents.files.printed import printed_text
from openpyxl.utils import column_index_from_string, get_column_letter
from openpyxl.utils.cell import coordinate_to_tuple, range_boundaries
from PIL import Image, ImageDraw

BUDGET = 14_000
SPREADSHEETS = frozenset({".xlsx", ".xlsm", ".xls"})
WORD = frozenset({".docx"})
IMAGES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"})
PDF = frozenset({".pdf"})


class LookError(RuntimeError):
    """User-facing CLI error for invalid coordinates or unreadable inputs."""


def _flat(text: str, limit: int = 0) -> str:
    cleaned = text.replace("\r", "").replace("\n", "⏎")
    return cleaned[:limit] + "…" if limit and len(cleaned) > limit else cleaned


def _squeeze(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _shown(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    return str(value)


def _cell_name(row: int, col: int) -> str:
    return f"{get_column_letter(col)}{row}"


def _ranges(numbers: list[int]) -> str:
    if not numbers:
        return ""
    spans: list[str] = []
    start = last = numbers[0]
    for number in [*numbers[1:], numbers[-1] + 2]:
        if number != last + 1:
            spans.append(str(start) if start == last else f"{start}–{last}")
            start = number
        last = number
    return "、".join(spans)


def _parse_area(area: str) -> tuple[int, int, int, int]:
    text = area.strip()
    if ":" not in text:
        try:
            row, col = coordinate_to_tuple(text)
        except ValueError as exc:
            raise LookError(f"无效单元格范围：{area}") from exc
        return row, col, row, col
    try:
        min_col, min_row, max_col, max_row = range_boundaries(text)
    except ValueError as exc:
        raise LookError(f"无效单元格范围：{area}") from exc
    if None in (min_col, min_row, max_col, max_row):
        raise LookError(f"请使用显式行列范围（如 A1:M40）：{area}")
    assert min_row is not None and min_col is not None and max_row is not None and max_col is not None
    return min_row, min_col, max_row, max_col


def _quiet_load_workbook(path: Path) -> Any:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return load_excel_workbook(str(path))


def _xml_local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _norm_zip_target(base_dir: str, target: str) -> str:
    cleaned = target.strip().replace("\\", "/")
    if not cleaned:
        return ""
    if cleaned.startswith("/"):
        return posixpath.normpath(cleaned.lstrip("/"))
    return posixpath.normpath(posixpath.join(base_dir, cleaned))


def _xlsx_sheet_map(zf: zipfile.ZipFile) -> dict[str, str]:
    if "xl/workbook.xml" not in zf.namelist():
        return {}
    wb_xml = ET.fromstring(zf.read("xl/workbook.xml"))
    rel_map: dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in zf.namelist():
        for rel in ET.fromstring(zf.read("xl/_rels/workbook.xml.rels")):
            if _xml_local(rel.tag) == "Relationship":
                rel_map[rel.attrib.get("Id", "")] = rel.attrib.get("Target", "")
    rel_attr = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    sheets: dict[str, str] = {}
    for node in wb_xml.iter():
        if _xml_local(node.tag) == "sheet":
            name = node.attrib.get("name", "")
            target = _norm_zip_target("xl", rel_map.get(node.attrib.get(rel_attr, ""), ""))
            if name and target in zf.namelist():
                sheets[name] = target
    return sheets


def _xlsx_comments(path: Path) -> dict[str, dict[str, str]]:
    if path.suffix.lower() not in {".xlsx", ".xlsm"}:
        return {}
    result: dict[str, dict[str, str]] = {}
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = set(zf.namelist())
            for title, sheet_path in _xlsx_sheet_map(zf).items():
                rels_path = posixpath.join(posixpath.dirname(sheet_path), "_rels", f"{posixpath.basename(sheet_path)}.rels")
                if rels_path not in names:
                    continue
                for rel in ET.fromstring(zf.read(rels_path)):
                    if _xml_local(rel.tag) != "Relationship" or "comments" not in rel.attrib.get("Type", "").lower():
                        continue
                    c_path = _norm_zip_target(posixpath.dirname(sheet_path), rel.attrib.get("Target", ""))
                    if c_path not in names:
                        continue
                    notes: dict[str, str] = {}
                    for node in ET.fromstring(zf.read(c_path)).iter():
                        if _xml_local(node.tag) == "comment":
                            ref_coord = node.attrib.get("ref", "")
                            txt_node = next((ch for ch in node if _xml_local(ch.tag) == "text"), None)
                            txt = "".join(txt_node.itertext()).strip() if txt_node is not None else ""
                            if ref_coord and txt:
                                notes[ref_coord] = txt
                    if notes:
                        result[title] = notes
    except Exception:
        return {}
    return result


def _sheet_checkboxes(path: Path, sheet_name: str) -> list[tuple[int, int, str, bool]]:
    """Extract (row, col, caption, checked) for OOXML form/ActiveX and VML checkboxes."""
    if path.suffix.lower() not in {".xlsx", ".xlsm"}:
        return []
    found: list[tuple[int, int, str, bool]] = []
    seen: set[tuple[int, int, str, bool]] = set()
    rel_attr = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = set(zf.namelist())
            sheet_path = _xlsx_sheet_map(zf).get(sheet_name, "")
            if not sheet_path:
                return []
            rels_path = posixpath.join(posixpath.dirname(sheet_path), "_rels", f"{posixpath.basename(sheet_path)}.rels")
            rel_map: dict[str, str] = {}
            if rels_path in names:
                for rel in ET.fromstring(zf.read(rels_path)):
                    if _xml_local(rel.tag) == "Relationship":
                        rel_map[rel.attrib.get("Id", "")] = rel.attrib.get("Target", "")

            sheet_xml = ET.fromstring(zf.read(sheet_path))
            vml_captions: list[tuple[int | None, int | None, str, bool]] = []
            for node in sheet_xml.iter():
                if _xml_local(node.tag) != "legacyDrawing":
                    continue
                vml_path = _norm_zip_target(posixpath.dirname(sheet_path), rel_map.get(node.attrib.get(rel_attr, ""), ""))
                if not vml_path or vml_path not in names:
                    continue
                vml_raw = zf.read(vml_path).decode("utf-8", errors="replace")
                vml_raw = re.sub(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", "&amp;", vml_raw)
                for shape in ET.fromstring(vml_raw).iter():
                    client = next((ch for ch in shape if _xml_local(ch.tag) == "ClientData"), None)
                    if client is None or client.attrib.get("ObjectType", "").casefold() != "checkbox":
                        continue
                    textbox = next((ch for ch in shape if _xml_local(ch.tag) == "textbox"), None)
                    caption = _squeeze("".join(textbox.itertext())) if textbox is not None else ""
                    checked_node = next((ch for ch in client if _xml_local(ch.tag) == "Checked"), None)
                    checked = checked_node is not None and (checked_node.text is None or checked_node.text.strip() in {"", "1", "true", "True"})
                    anchor_node = next((ch for ch in client if _xml_local(ch.tag) == "Anchor"), None)
                    r_idx: int | None = None
                    c_idx: int | None = None
                    if anchor_node is not None and anchor_node.text:
                        nums = [p.strip() for p in anchor_node.text.split(",")]
                        if len(nums) >= 4 and nums[0].isdigit() and nums[2].isdigit():
                            c_idx = int(nums[0]) + 1
                            r_idx = int(nums[2]) + 1
                    vml_captions.append((r_idx, c_idx, caption, checked))

            for r_idx, c_idx, caption, checked in vml_captions:
                if r_idx is not None and c_idx is not None:
                    rec = (r_idx, c_idx, caption, checked)
                    if rec not in seen:
                        seen.add(rec)
                        found.append(rec)

            for control in sheet_xml.iter():
                if _xml_local(control.tag) != "control":
                    continue
                target = _norm_zip_target(posixpath.dirname(sheet_path), rel_map.get(control.attrib.get(rel_attr, ""), ""))
                if not target or target not in names:
                    continue
                props = ET.fromstring(zf.read(target)).attrib
                if props.get("objectType", "").casefold() != "checkbox":
                    continue
                state = str(props.get("checked") or props.get("val") or "0").strip().casefold()
                if state not in {"checked", "1", "true", "unchecked", "0", "false"}:
                    continue
                checked = state in {"checked", "1", "true"}
                r_idx = None
                c_idx = None
                for sub in control.iter():
                    lname = _xml_local(sub.tag)
                    txt = (sub.text or "").strip()
                    if lname == "row" and r_idx is None and txt.isdigit():
                        r_idx = int(txt) + 1
                    elif lname == "col" and c_idx is None and txt.isdigit():
                        c_idx = int(txt) + 1
                if r_idx is not None and c_idx is not None:
                    caption = str(control.attrib.get("name") or "")
                    if not any(er == r_idx and ec == c_idx and echk == checked for er, ec, _, echk in found):
                        rec = (r_idx, c_idx, caption, checked)
                        if rec not in seen:
                            seen.add(rec)
                            found.append(rec)
    except Exception:
        return []
    found.sort(key=lambda item: (item[0], item[1]))
    return found


def _uncached_formulas(path: Path) -> dict[str, dict[tuple[int, int], str]]:
    if path.suffix.lower() not in {".xlsx", ".xlsm"}:
        return {}
    result: dict[str, dict[tuple[int, int], str]] = {}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        cached_wb = _quiet_load_workbook(path)
        formula_wb = openpyxl.load_workbook(path, data_only=False, read_only=False)
    try:
        for sheet_name in formula_wb.sheetnames:
            if sheet_name not in cached_wb.sheetnames:
                continue
            ws_f = formula_wb[sheet_name]
            ws_c = cached_wb[sheet_name]
            missing: dict[tuple[int, int], str] = {}
            for row in ws_f.iter_rows(min_row=1, max_row=ws_f.max_row or 1, max_col=ws_f.max_column or 1):
                for cell in row:
                    val = cell.value
                    if isinstance(val, str) and val.startswith("="):
                        cached_val = ws_c.cell(cell.row, cell.column).value
                        if cached_val is None:
                            missing[(cell.row, cell.column)] = val
            if missing:
                result[sheet_name] = missing
    finally:
        cached_wb.close()
        formula_wb.close()
    return result


def _sheet_pictures(path: Path, sheet_name: str) -> list[tuple[tuple[int, int, int, int], bytes | None]]:
    suffix = path.suffix.lower()
    try:
        if suffix in {".xlsx", ".xlsm"}:
            return xlsx_pictures(str(path), sheet_name)
        if suffix == ".xls":
            return xls_pictures(str(path), sheet_name)
    except Exception:
        return []
    return []


def _merged_lookup(ws: Any) -> tuple[list[tuple[int, int, int, int]], dict[tuple[int, int], tuple[int, int]]]:
    merged: list[tuple[int, int, int, int]] = []
    anchors: dict[tuple[int, int], tuple[int, int]] = {}
    for rng in ws.merged_cells.ranges:
        r1, c1, r2, c2 = rng.min_row, rng.min_col, rng.max_row, rng.max_col
        merged.append((r1, c1, r2, c2))
        for r in range(r1, r2 + 1):
            for c in range(c1, c2 + 1):
                anchors[(r, c)] = (r1, c1)
    return merged, anchors


def _image_magic_ext(raw: bytes) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if raw.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if raw.startswith(b"BM"):
        return ".bmp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return ".webp"
    if raw.startswith((b"II*\x00", b"MM\x00*")):
        return ".tiff"
    if len(raw) >= 44 and raw[40:44] == b" EMF":
        return ".emf"
    if raw.startswith(b"\xd7\xcd\xc6\x9a"):
        return ".wmf"
    return ".bin"


def _grid_square(page_rect: fitz.Rect, bbox: tuple[float, float, float, float]) -> str:
    if page_rect.width <= 0 or page_rect.height <= 0:
        return "A1"
    cx = max(0.0, min(0.999, ((bbox[0] + bbox[2]) / 2.0 - page_rect.x0) / page_rect.width))
    cy = max(0.0, min(0.999, ((bbox[1] + bbox[3]) / 2.0 - page_rect.y0) / page_rect.height))
    return f"{chr(65 + int(cx * 10))}{int(cy * 10) + 1}"


def cmd_outline(args: argparse.Namespace) -> None:
    path = Path(args.file)
    if not path.is_file():
        raise LookError(f"文件不存在：{path}")
    suffix = path.suffix.lower()
    print(path.name)
    if suffix in SPREADSHEETS:
        formulas_by_sheet = _uncached_formulas(path)
        wb = _quiet_load_workbook(path)
        try:
            for ws in wb.worksheets:
                rows = ws.max_row or 0
                cols = ws.max_column or 0
                merged_count = len(ws.merged_cells.ranges)
                pics = _sheet_pictures(path, ws.title)
                cbs = _sheet_checkboxes(path, ws.title)
                comments = sum(1 for row in ws.iter_rows(min_row=1, max_row=max(1, rows), max_col=max(1, cols)) for cell in row if getattr(cell, "comment", None) is not None)
                notes = [
                    f"{rows} 行 × {cols} 列（到 {get_column_letter(cols) if cols else 'A'} 列）",
                    f"合并区域 {merged_count} 处",
                ]
                uncached = len(formulas_by_sheet.get(ws.title, {}))
                if uncached:
                    notes.append(f"无缓存值的公式 {uncached} 格（值未知，不是空白）")
                if comments:
                    notes.append(f"批注 {comments} 格")
                if cbs:
                    checked_count = sum(1 for _, _, _, chk in cbs if chk)
                    notes.append(f"表单复选框 {len(cbs)} 个（已勾 {checked_count} 个）")
                if pics:
                    notes.append(f"嵌入图片/图形 {len(pics)} 处")
                if getattr(ws, "sheet_state", "visible") != "visible":
                    notes.append(f"隐藏状态={ws.sheet_state}")
                print(f"  工作表「{ws.title}」：{'，'.join(notes)}")
        finally:
            wb.close()
        if suffix in {".xlsx", ".xlsm"}:
            with zipfile.ZipFile(path) as zf:
                charts = [name for name in zf.namelist() if name.startswith("xl/charts/") and name.endswith(".xml")]
                if charts:
                    print(f"  原生 OOXML 图表：{len(charts)} 个（{', '.join(Path(c).name for c in charts[:8])}）")
        print("提示：用 `python -m agent.look scan` 做整表列投影/判空/唯一值/公式核算，用 `cells` 读窗口，用 `pictures` 导出浮动图片/印章。")
    elif suffix in WORD:
        doc = docx.Document(str(path))
        filled = sum(1 for p in doc.paragraphs if p.text.strip())
        print(f"  段落：{len(doc.paragraphs)} 段（非空 {filled} 段）")
        for idx, table in enumerate(doc.tables, 1):
            col_count = max((len(row.cells) for row in table.rows), default=0)
            print(f"  表 {idx}：{len(table.rows)} 行 × {col_count} 列")
    elif suffix in IMAGES:
        with Image.open(path) as im:
            print(f"  图像文件：{im.format}，{im.width}×{im.height} px，无文字层（请直接看图核实）。")
    elif suffix in PDF:
        with fitz.open(path) as doc:
            scans: list[int] = []
            lines: list[str] = []
            for idx in range(doc.page_count):
                page = doc[idx]
                text = printed_text(page).strip()
                if not text:
                    scans.append(idx + 1)
                imgs = len(page.get_image_info())
                summary = f"{len(text)} 字" if text else "扫描页（无文字层）"
                preview = f" | {_flat(_squeeze(text), 70)}" if text else ""
                lines.append(f"  第 {idx + 1} 页：{summary}，图片 {imgs} 张（{page.rect.width:.0f}×{page.rect.height:.0f} pt）{preview}")
            print(f"  共 {doc.page_count} 页；有文字层 {doc.page_count - len(scans)} 页，扫描页 {len(scans)} 页" + (f"（第 {_ranges(scans)} 页）" if scans else ""))
            for line in lines:
                print(line)
        print("提示：有文字层用 `python -m agent.look page` 读取可见文字；扫描页或图形印章用 `python -m agent.look render` 渲染 PNG 查看。")
    else:
        raw = path.read_bytes()
        print(f"  原始文件：{len(raw)} 字节")


def cmd_cells(args: argparse.Namespace) -> None:
    path = Path(args.file)
    if not path.is_file() or path.suffix.lower() not in SPREADSHEETS:
        raise LookError(f"不是有效的工作簿文件：{path}")
    formulas_by_sheet = _uncached_formulas(path)
    wb = _quiet_load_workbook(path)
    try:
        wanted = args.sheet or []
        if not wanted:
            if len(wb.worksheets) > 1:
                names = "、".join(ws.title for ws in wb.worksheets)
                raise LookError(f"多工作表文件请用 --sheet 指定表名（或 --sheet '*'）：{names}")
            sheets = [wb.worksheets[0]]
        elif "*" in wanted:
            sheets = [ws for ws in wb.worksheets if getattr(ws, "sheet_state", "visible") == "visible" or len(wb.worksheets) == 1]
        else:
            missing = [name for name in wanted if name not in wb.sheetnames]
            if missing:
                raise LookError(f"工作表不存在：{missing}；可选：{wb.sheetnames}")
            sheets = [wb[name] for name in wanted]

        areas = args.range or [None]
        several = len(sheets) * len(areas) > 1
        per_block_budget = max(800, BUDGET // (len(sheets) * len(areas))) if several else BUDGET
        for ws in sheets:
            pics = _sheet_pictures(path, ws.title)
            cbs = _sheet_checkboxes(path, ws.title)
            formulas = formulas_by_sheet.get(ws.title, {})
            merged, anchors = _merged_lookup(ws)
            for area in areas:
                _print_sheet_cells(
                    path=path,
                    ws=ws,
                    area=area,
                    max_rows_arg=args.rows,
                    budget=per_block_budget,
                    merged=merged,
                    anchors=anchors,
                    formulas=formulas,
                    pics=pics,
                    checkboxes=cbs,
                    brief=several,
                )
    finally:
        wb.close()


def _print_sheet_cells(
    *,
    path: Path,
    ws: Any,
    area: str | None,
    max_rows_arg: int,
    budget: int,
    merged: list[tuple[int, int, int, int]],
    anchors: dict[tuple[int, int], tuple[int, int]],
    formulas: dict[tuple[int, int], str],
    pics: list[tuple[tuple[int, int, int, int], bytes | None]],
    checkboxes: list[tuple[int, int, str, bool]] = (),  # type: ignore[assignment]
    brief: bool,
) -> None:
    pic_max_row = max((anchor[2] for anchor, _ in pics), default=0)
    pic_max_col = max((anchor[3] for anchor, _ in pics), default=0)
    cb_max_row = max((r for r, _, _, _ in checkboxes), default=0)
    cb_max_col = max((c for _, c, _, _ in checkboxes), default=0)
    total_rows = max(ws.max_row or 0, pic_max_row, cb_max_row)
    total_cols = max(ws.max_column or 0, pic_max_col, cb_max_col)
    if total_rows == 0 or total_cols == 0:
        print(f"工作表「{ws.title}」为空。")
        return
    r1, c1, r2, c2 = _parse_area(area) if area else (1, 1, total_rows, total_cols)
    r2, c2 = min(r2, total_rows), min(c2, total_cols)
    if r1 > r2 or c1 > c2:
        print(f"「{ws.title}」{area} 超出有效范围（本表共 {total_rows} 行 × {total_cols} 列）。")
        return

    pic_markers: dict[tuple[int, int], list[str]] = {}
    pic_covered_rows: set[int] = set()
    for idx, ((pr1, pc1, pr2, pc2), raw) in enumerate(pics, 1):
        if pr1 <= r2 and pr2 >= r1 and pc1 <= c2 and pc2 >= c1:
            at = (max(r1, pr1), max(c1, pc1))
            span = f"{_cell_name(pr1, pc1)}:{_cell_name(pr2, pc2)}" if (pr1, pc1) != (pr2, pc2) else _cell_name(pr1, pc1)
            size_note = f"，{len(raw)}B" if raw else ""
            pic_markers.setdefault(at, []).append(f"〔图#{idx} 覆盖 {span}{size_note}〕")
            pic_covered_rows.update(range(max(r1, pr1), min(r2, pr2) + 1))
    for cb_r, cb_c, caption, checked in checkboxes:
        if r1 <= cb_r <= r2 and c1 <= cb_c <= c2:
            state_label = "已勾" if checked else "未勾"
            cap = f"({caption})" if caption else ""
            pic_markers.setdefault((cb_r, cb_c), []).append(f"〔复选框{cap}：{state_label}〕")
            pic_covered_rows.add(cb_r)

    lines: list[str] = []
    blanks: list[int] = []
    used = 0
    row = r1
    while row <= r2 and (row - r1) < max_rows_arg:
        parts: list[str] = []
        continuation = row in pic_covered_rows
        for col in range(c1, c2 + 1):
            coord = _cell_name(row, col)
            cell = ws.cell(row, col)
            if getattr(cell, "comment", None) is not None and cell.comment.text:
                parts.append(f"{coord}〔批注，仅作备注不作正文〕={json.dumps(_flat(cell.comment.text, 80), ensure_ascii=False)}")
            here_pics = "".join(pic_markers.get((row, col), ()))
            anchor = anchors.get((row, col), (row, col))
            anchor_val = ws.cell(*anchor).value
            anchor_formula = formulas.get(anchor)
            anchor_occupied = anchor_val is not None or anchor_formula is not None
            if anchor != (row, col):
                entry_point = (max(r1, anchor[0]), max(c1, anchor[1]))
                if (row, col) != entry_point:
                    continuation |= anchor_occupied
                    if here_pics:
                        parts.append(f"{coord}={here_pics}")
                    continue
                if not anchor_occupied:
                    if here_pics:
                        parts.append(f"{coord}=〔合并自 {_cell_name(*anchor)}，主格空〕{here_pics}")
                    continue
            text = ""
            if anchor_val is not None:
                text = "〔空字符串〕" if anchor_val == "" else _flat(_shown(anchor_val))
            elif anchor_formula is not None:
                text = f"〔公式无缓存值，值未知：{_flat(anchor_formula, 60)}〕"
            if text or here_pics:
                origin = f"〔合并自 {_cell_name(*anchor)}〕" if anchor != (row, col) else ""
                parts.append(f"{coord}={origin}{text}{here_pics}")
        line = " | ".join(parts)
        if used and used + len(line) > budget:
            break
        if parts:
            if blanks:
                lines.append(f"（第 {_ranges(blanks)} 行在所选列内为空）")
                blanks = []
            lines.append(line)
            used += len(line)
        elif not continuation:
            blanks.append(row)
        row += 1
    if blanks:
        lines.append(f"（第 {_ranges(blanks)} 行在所选列内为空）")
    last = row - 1
    header = f"「{ws.title}」{_cell_name(r1, c1)}:{_cell_name(last, c2)}（本表共 {total_rows} 行 × {total_cols} 列）"
    print(header)
    if lines:
        print("\n".join(f"  {ln}" if brief else ln for ln in lines))
    if not brief:
        in_view_merged = [f"{_cell_name(a, b)}:{_cell_name(c, d)}" for a, b, c, d in merged if a <= last and c >= r1 and b <= c2 and d >= c1]
        if in_view_merged:
            suffix = " 等" if len(in_view_merged) > 50 else ""
            print(f"合并区域（宿主按左上角主格取值）：{'、'.join(in_view_merged[:50])}{suffix}")
    unshown: list[str] = []
    if last < r2:
        next_range = f"{_cell_name(last + 1, c1)}:{_cell_name(r2, c2)}"
        unshown.append(f"第 {last + 1}–{r2} 行（继续：`python -m agent.look cells {str(path)!r} --sheet {ws.title!r} --range {next_range}`）")
    if area and (r1 > 1 or r2 < total_rows or c1 > 1 or c2 < total_cols):
        unshown.append("所选范围外的其他行列")
    print("未显示：" + "；".join(unshown) if unshown else "所选工作表范围已完整显示。")


def _parse_columns(spec: str, *, max_col: int) -> list[int]:
    cols: list[int] = []
    for raw in spec.split(","):
        token = raw.strip().upper()
        if not token:
            continue
        if ":" in token:
            left, right = token.split(":", 1)
            try:
                c1 = column_index_from_string(left.strip())
                c2 = column_index_from_string(right.strip())
            except ValueError as exc:
                raise LookError(f"无效列范围：{raw}") from exc
            if c1 > c2:
                c1, c2 = c2, c1
            cols.extend(c for c in range(c1, c2 + 1) if c <= max_col)
        else:
            try:
                c = column_index_from_string(token)
            except ValueError as exc:
                raise LookError(f"无效列名：{raw}") from exc
            if c <= max_col:
                cols.append(c)
    deduped = list(dict.fromkeys(cols))
    if not deduped:
        raise LookError(f"所选列超出工作表有效列数（共 {max_col} 列）：{spec}")
    return deduped


def _to_decimal(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, Decimal)):
        return Decimal(val)
    if isinstance(val, float):
        return Decimal(str(val))
    text = str(val).strip().replace(",", "")
    if not text:
        return None
    if text.endswith("%") and len(text) > 1:
        try:
            return Decimal(text[:-1].strip()) / Decimal(100)
        except InvalidOperation:
            return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


_COL_TOKEN_RE = re.compile(r"\b([A-Z]{1,3})\b")


def _eval_decimal_ast(node: ast.AST, env: dict[str, Decimal]) -> Decimal:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return Decimal(str(node.value))
    if isinstance(node, ast.Name):
        if node.id not in env:
            raise ValueError(f"missing:{node.id}")
        return env[node.id]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        operand = _eval_decimal_ast(node.operand, env)
        return operand if isinstance(node.op, ast.UAdd) else -operand
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
        left = _eval_decimal_ast(node.left, env)
        right = _eval_decimal_ast(node.right, env)
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if right == 0:
            raise ZeroDivisionError
        return left / right
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"abs", "min", "max", "round"}:
        args = [_eval_decimal_ast(arg, env) for arg in node.args]
        if node.func.id == "abs" and len(args) == 1:
            return abs(args[0])
        if node.func.id == "min" and args:
            return min(args)
        if node.func.id == "max" and args:
            return max(args)
        if node.func.id == "round" and len(args) in {1, 2}:
            digits = int(args[1]) if len(args) == 2 else 0
            quant = Decimal(1).scaleb(-digits)
            return args[0].quantize(quant)
    raise LookError("不支持的算术表达式（仅支持列字母、常数、+ - * / 及 abs/min/max/round）")


def _parse_check_expr(expr: str) -> tuple[str, ast.AST, ast.AST, set[str]]:
    normalized = re.sub(r"(?<![<>!=])=(?!=)", "==", expr.strip())
    try:
        parsed = ast.parse(normalized, mode="eval").body
    except SyntaxError as exc:
        raise LookError(f"无效 --check 表达式：{expr}") from exc
    if not isinstance(parsed, ast.Compare) or len(parsed.ops) != 1 or len(parsed.comparators) != 1:
        raise LookError(f"--check 需要单个比较式（如 'E * H * K = L' 或 'I >= 1.33'）：{expr}")
    op = parsed.ops[0]
    op_map: dict[type[ast.cmpop], str] = {
        ast.Eq: "==",
        ast.NotEq: "!=",
        ast.Lt: "<",
        ast.LtE: "<=",
        ast.Gt: ">",
        ast.GtE: ">=",
    }
    if type(op) not in op_map:
        raise LookError(f"--check 不支持的比较符：{expr}")
    referenced = {node.id for side in (parsed.left, parsed.comparators[0]) for node in ast.walk(side) if isinstance(node, ast.Name) and node.id not in {"abs", "min", "max", "round"}}
    for col_name in referenced:
        try:
            column_index_from_string(col_name)
        except ValueError as exc:
            raise LookError(f"--check 中未知列名 {col_name!r}：{expr}") from exc
    return op_map[type(op)], parsed.left, parsed.comparators[0], referenced


def _compare_decimals(op: str, left: Decimal, right: Decimal) -> bool:
    tol = Decimal("1e-6")
    if op == "==":
        return abs(left - right) <= tol
    if op == "!=":
        return abs(left - right) > tol
    if op == "<":
        return left < right - tol
    if op == "<=":
        return left <= right + tol
    if op == ">":
        return left > right + tol
    return left >= right - tol


def _parse_where_clause(spec: str, *, max_col: int) -> tuple[int, str, str]:
    for op in ("!=", "~=", "="):
        if op in spec:
            col_raw, pattern = spec.split(op, 1)
            try:
                col_idx = column_index_from_string(col_raw.strip().upper())
            except ValueError as exc:
                raise LookError(f"--where 列名无效：{spec}") from exc
            if col_idx > max_col:
                raise LookError(f"--where 列超出本表列数（共 {max_col} 列）：{spec}")
            return col_idx, op, pattern.strip()
    raise LookError(f"--where 格式应为 COL=文本、COL!=文本 或 COL~=正则：{spec}")


def cmd_scan(args: argparse.Namespace) -> None:
    path = Path(args.file)
    if not path.is_file() or path.suffix.lower() not in SPREADSHEETS:
        raise LookError(f"`scan` 仅支持工作簿文件：{path}")
    if not any((args.columns, args.empty, args.distinct, args.check)):
        raise LookError("`scan` 请至少指定 --columns、--empty、--distinct 或 --check 之一")

    formulas_by_sheet = _uncached_formulas(path)
    wb = _quiet_load_workbook(path)
    try:
        if not args.sheet:
            if len(wb.worksheets) > 1:
                names = "、".join(ws.title for ws in wb.worksheets)
                raise LookError(f"多工作表文件请用 --sheet 指定表名：{names}")
            ws = wb.worksheets[0]
        else:
            if args.sheet not in wb.sheetnames:
                raise LookError(f"工作表不存在：{args.sheet}；可选：{wb.sheetnames}")
            ws = wb[args.sheet]

        pics = _sheet_pictures(path, ws.title)
        cbs = _sheet_checkboxes(path, ws.title)
        formulas = formulas_by_sheet.get(ws.title, {})
        _, anchors = _merged_lookup(ws)
        total_rows = max(ws.max_row or 0, max((a[2] for a, _ in pics), default=0), max((r for r, _, _, _ in cbs), default=0))
        total_cols = max(ws.max_column or 0, max((a[3] for a, _ in pics), default=0), max((c for _, c, _, _ in cbs), default=0))
        if total_rows == 0 or total_cols == 0:
            print(f"工作表「{ws.title}」为空。")
            return

        r1, c1, r2, c2 = _parse_area(args.range) if args.range else (1, 1, total_rows, total_cols)
        r2, c2 = min(r2, total_rows), min(c2, total_cols)
        if r1 > r2 or c1 > c2:
            print(f"「{ws.title}」{args.range} 超出有效范围（本表共 {total_rows} 行 × {total_cols} 列）。")
            return

        overlay_cells: set[tuple[int, int]] = set()
        cb_by_cell: dict[tuple[int, int], list[str]] = {}
        for (pr1, pc1, pr2, pc2), _ in pics:
            for rr in range(max(r1, pr1), min(r2, pr2) + 1):
                for cc in range(max(1, pc1), min(total_cols, pc2) + 1):
                    overlay_cells.add((rr, cc))
        for cb_r, cb_c, caption, checked in cbs:
            overlay_cells.add((cb_r, cb_c))
            cap = f"({caption})" if caption else ""
            cb_by_cell.setdefault((cb_r, cb_c), []).append(f"〔复选框{cap}：{'已勾' if checked else '未勾'}〕")

        def effective(row: int, col: int) -> tuple[Any, str | None, tuple[int, int]]:
            anc = anchors.get((row, col), (row, col))
            return ws.cell(*anc).value, formulas.get(anc), anc

        candidate_rows = list(range(r1, r2 + 1))
        for where_spec in args.where or ():
            w_col, w_op, w_pat = _parse_where_clause(where_spec, max_col=total_cols)
            filtered: list[int] = []
            for row in candidate_rows:
                val, _, _ = effective(row, w_col)
                txt = _squeeze(_shown(val))
                if w_op == "=" and w_pat.lower() in txt.lower():
                    filtered.append(row)
                elif w_op == "!=" and w_pat.lower() not in txt.lower():
                    filtered.append(row)
                elif w_op == "~=" and re.search(w_pat, txt, flags=re.IGNORECASE):
                    filtered.append(row)
            candidate_rows = filtered

        where_note = f"，筛选命中 {len(candidate_rows)}/{r2 - r1 + 1} 行" if args.where else f"，共扫描 {len(candidate_rows)} 行"
        print(f"「{ws.title}」扫描范围 R{r1}..R{r2}（本表 {total_rows} 行 × {total_cols} 列{where_note}）")

        if args.empty:
            empty_cols = _parse_columns(args.empty, max_col=total_cols)
            print("[判空统计]")
            for col in empty_cols:
                col_let = get_column_letter(col)
                filled_rows: list[int] = []
                blank_rows: list[int] = []
                merged_filled_rows: list[int] = []
                merged_blank_rows: list[int] = []
                uncached_rows: list[int] = []
                overlay_rows: list[int] = []
                for row in candidate_rows:
                    val, form, anc = effective(row, col)
                    is_slave = anc != (row, col)
                    has_val = val is not None and str(val).strip() != ""
                    if is_slave:
                        if has_val or form is not None:
                            merged_filled_rows.append(row)
                        else:
                            merged_blank_rows.append(row)
                    elif has_val:
                        filled_rows.append(row)
                    elif form is not None:
                        uncached_rows.append(row)
                    elif (row, col) in overlay_cells:
                        overlay_rows.append(row)
                    else:
                        blank_rows.append(row)
                summary_parts = [f"有值 {len(filled_rows)} 行"]
                if merged_filled_rows:
                    summary_parts.append(f"合并延续（主格有值）{len(merged_filled_rows)} 行（{_ranges(merged_filled_rows[:40])}）")
                if uncached_rows:
                    summary_parts.append(f"公式无缓存（值未知，非空白）{len(uncached_rows)} 行（{_ranges(uncached_rows[:40])}）")
                if overlay_rows:
                    summary_parts.append(f"图片/复选框覆盖 {len(overlay_rows)} 行（{_ranges(overlay_rows[:40])}）")
                if merged_blank_rows:
                    summary_parts.append(f"合并从格（主格亦空）{len(merged_blank_rows)} 行（{_ranges(merged_blank_rows[:40])}）")
                summary_parts.append(f"真空白 {len(blank_rows)} 行" + (f"（{_ranges(blank_rows[:60])}）" if blank_rows else ""))
                print(f"  列 {col_let}：{'；'.join(summary_parts)}")

        if args.distinct:
            dist_cols = _parse_columns(args.distinct, max_col=total_cols)
            print("[唯一值分布]")
            for col in dist_cols:
                col_let = get_column_letter(col)
                counts: Counter[str] = Counter()
                examples: dict[str, list[int]] = {}
                for row in candidate_rows:
                    val, form, anc = effective(row, col)
                    cbs_here = "".join(cb_by_cell.get((row, col), ()))
                    if val is not None and str(val).strip() != "":
                        key = _flat(_shown(val), 80) + cbs_here
                    elif form is not None:
                        key = "〔公式无缓存值〕"
                    elif cbs_here:
                        key = cbs_here
                    elif anc != (row, col):
                        key = "〔空白合并从格〕"
                    else:
                        key = "〔空白〕"
                    counts[key] += 1
                    examples.setdefault(key, []).append(row)
                items = [f"{k!r}×{cnt}（行 {_ranges(examples[k][:8])}）" for k, cnt in counts.most_common(30)]
                more = f" …另有 {len(counts) - 30} 种" if len(counts) > 30 else ""
                print(f"  列 {col_let}（共 {len(counts)} 种）：{'；'.join(items)}{more}")

        for expr in args.check or ():
            op_str, left_ast, right_ast, ref_cols = _parse_check_expr(expr)
            col_indices = {name: column_index_from_string(name) for name in sorted(ref_cols)}
            passed = 0
            failed_lines: list[str] = []
            skipped: list[int] = []
            uncached_hit: list[int] = []
            for row in candidate_rows:
                env: dict[str, Decimal] = {}
                raw_show: list[str] = []
                row_uncached = False
                missing_num = False
                for name, c_idx in col_indices.items():
                    val, form, _ = effective(row, c_idx)
                    if val is None and form is not None:
                        row_uncached = True
                        break
                    dec = _to_decimal(val)
                    if dec is None:
                        missing_num = True
                        break
                    env[name] = dec
                    raw_show.append(f"{name}{row}={_shown(val)}")
                if row_uncached:
                    uncached_hit.append(row)
                    continue
                if missing_num:
                    skipped.append(row)
                    continue
                try:
                    lv = _eval_decimal_ast(left_ast, env)
                    rv = _eval_decimal_ast(right_ast, env)
                except ZeroDivisionError:
                    failed_lines.append(f"  第 {row} 行（{', '.join(raw_show)}）：除零错误")
                    continue
                if _compare_decimals(op_str, lv, rv):
                    passed += 1
                else:
                    failed_lines.append(f"  第 {row} 行（{', '.join(raw_show)}）：左={lv.normalize()} 不满足 {op_str} 右={rv.normalize()}")
            extra_notes = []
            if uncached_hit:
                extra_notes.append(f"公式无缓存值 {len(uncached_hit)} 行（{_ranges(uncached_hit[:20])}）")
            if skipped:
                extra_notes.append(f"非数值/空跳过 {len(skipped)} 行")
            tail = f"；{'，'.join(extra_notes)}" if extra_notes else ""
            print(f"[公式/关系核算「{expr}」] 可算 {passed + len(failed_lines)} 行：满足 {passed} 行，不符 {len(failed_lines)} 行{tail}")
            for ln in failed_lines[:40]:
                print(ln)
            if len(failed_lines) > 40:
                print(f"  …另有 {len(failed_lines) - 40} 行不符")

        if args.columns:
            proj_cols = _parse_columns(args.columns, max_col=total_cols)
            print(f"[列投影 {','.join(get_column_letter(c) for c in proj_cols)}]")
            used = 0
            shown_rows = 0
            last_row_shown = r1 - 1
            blank_span: list[int] = []
            for row in candidate_rows:
                if shown_rows >= args.rows:
                    break
                parts: list[str] = []
                for col in proj_cols:
                    coord = _cell_name(row, col)
                    val, form, anc = effective(row, col)
                    cbs_here = "".join(cb_by_cell.get((row, col), ()))
                    origin = f"〔合并自 {_cell_name(*anc)}〕" if anc != (row, col) else ""
                    if val is not None and str(val) != "":
                        parts.append(f"{coord}={origin}{_flat(_shown(val), 90)}{cbs_here}")
                    elif form is not None:
                        parts.append(f"{coord}={origin}〔公式无缓存：{_flat(form, 45)}〕{cbs_here}")
                    elif cbs_here:
                        parts.append(f"{coord}={cbs_here}")
                if not parts:
                    blank_span.append(row)
                    last_row_shown = row
                    continue
                if blank_span:
                    print(f"  （第 {_ranges(blank_span)} 行在所选列为空）")
                    blank_span = []
                line = f"  R{row}: " + " | ".join(parts)
                if used and used + len(line) > BUDGET:
                    break
                print(line)
                used += len(line)
                shown_rows += 1
                last_row_shown = row
            if blank_span:
                print(f"  （第 {_ranges(blank_span)} 行在所选列为空）")
            remaining = [r for r in candidate_rows if r > last_row_shown]
            if remaining:
                print(f"  未显示后续 {len(remaining)} 行（起始行 R{remaining[0]}，可用 `--range A{remaining[0]}:{get_column_letter(total_cols)}{r2}` 继续）。")
    finally:
        wb.close()


def cmd_find(args: argparse.Namespace) -> None:
    target = Path(args.target)
    if args.target == "*":
        base = Path("files")
        paths = sorted(p for p in base.rglob("*") if p.is_file()) if base.is_dir() else []
    elif target.is_dir():
        paths = sorted(p for p in target.rglob("*") if p.is_file())
    elif target.is_file():
        paths = [target]
    else:
        raise LookError(f"未找到目标文件或目录：{args.target}")
    if args.sheet and len(paths) != 1:
        raise LookError("--sheet 只能用于单个工作簿文件")

    queries = [(term, _squeeze(term).lower()) for term in args.text if _squeeze(term)]
    hits_by_term: dict[str, list[str]] = {term: [] for term, _ in queries}
    blind: set[str] = set()

    for path in paths:
        suffix = path.suffix.lower()
        label = path.name
        if suffix in {".xlsx", ".xlsm"}:
            comments_map = _xlsx_comments(path)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
            try:
                if args.sheet and args.sheet not in wb.sheetnames:
                    raise LookError(f"工作表不存在：{args.sheet}；可选：{wb.sheetnames}")
                sheet_names = [args.sheet] if args.sheet else list(wb.sheetnames)
                for sname in sheet_names:
                    ws = wb[sname]
                    for r_idx, row_vals in enumerate(ws.iter_rows(values_only=True), 1):
                        for c_idx, raw_val in enumerate(row_vals, 1):
                            if raw_val is None:
                                continue
                            val = _shown(raw_val)
                            if not val:
                                continue
                            sq = _squeeze(val).lower()
                            coord: str | None = None
                            for term, needle in queries:
                                if needle in sq:
                                    coord = coord or _cell_name(r_idx, c_idx)
                                    hits_by_term[term].append(f"{label} {sname}!{coord}={_flat(val, 120)}")
                    for coord_key, c_text in comments_map.get(sname, {}).items():
                        sq_c = _squeeze(c_text).lower()
                        for term, needle in queries:
                            if needle in sq_c:
                                hits_by_term[term].append(f"{label} {sname}!{coord_key}〔批注〕={_flat(c_text, 100)}")
                    for cb_r, cb_c, caption, checked in _sheet_checkboxes(path, sname):
                        if caption:
                            sq_cb = _squeeze(caption).lower()
                            for term, needle in queries:
                                if needle in sq_cb:
                                    state = "已勾" if checked else "未勾"
                                    hits_by_term[term].append(f"{label} {sname}!{_cell_name(cb_r, cb_c)}〔复选框：{state}〕={_flat(caption, 100)}")
                    if _sheet_pictures(path, sname):
                        blind.add(f"{label}「{sname}」的浮动图片/印章")
            finally:
                wb.close()
        elif suffix == ".xls":
            wb = _quiet_load_workbook(path)
            try:
                if args.sheet and args.sheet not in wb.sheetnames:
                    raise LookError(f"工作表不存在：{args.sheet}；可选：{wb.sheetnames}")
                sheets = [wb[args.sheet]] if args.sheet else wb.worksheets
                for ws in sheets:
                    for row in ws.iter_rows(min_row=1, max_row=ws.max_row or 0, max_col=ws.max_column or 0):
                        for cell in row:
                            val = _shown(cell.value)
                            if val:
                                sq = _squeeze(val).lower()
                                for term, needle in queries:
                                    if needle in sq:
                                        hits_by_term[term].append(f"{label} {ws.title}!{cell.coordinate}={_flat(val, 120)}")
                            if getattr(cell, "comment", None) is not None and cell.comment.text:
                                sq_c = _squeeze(cell.comment.text).lower()
                                for term, needle in queries:
                                    if needle in sq_c:
                                        hits_by_term[term].append(f"{label} {ws.title}!{cell.coordinate}〔批注〕={_flat(cell.comment.text, 100)}")
                    if _sheet_pictures(path, ws.title):
                        blind.add(f"{label}「{ws.title}」的浮动图片/印章")
            finally:
                wb.close()
        elif suffix in WORD:
            doc = docx.Document(str(path))
            for idx, para in enumerate(doc.paragraphs, 1):
                sq = _squeeze(para.text).lower()
                if sq:
                    for term, needle in queries:
                        if needle in sq:
                            hits_by_term[term].append(f"{label} paragraph:{idx}={_flat(para.text, 120)}")
            for t_idx, table in enumerate(doc.tables, 1):
                for r_idx, row in enumerate(table.rows, 1):
                    for c_idx, cell in enumerate(row.cells, 1):
                        sq = _squeeze(cell.text).lower()
                        if sq:
                            for term, needle in queries:
                                if needle in sq:
                                    hits_by_term[term].append(f"{label} table:{t_idx}:{r_idx}:{c_idx}={_flat(cell.text, 120)}")
        elif suffix in PDF:
            with fitz.open(path) as doc:
                for idx in range(doc.page_count):
                    page = doc[idx]
                    text = printed_text(page)
                    if not text.strip():
                        blind.add(f"{label} 第 {idx + 1} 页（扫描页）")
                        continue
                    squeezed = _squeeze(text)
                    low = squeezed.lower()
                    for term, needle in queries:
                        pos = low.find(needle)
                        if pos >= 0:
                            snippet = squeezed[max(0, pos - 35) : pos + len(needle) + 45]
                            hits_by_term[term].append(f"{label} page:{idx + 1}=…{snippet}…")
                    if page.get_image_info():
                        blind.add(f"{label} 第 {idx + 1} 页内图像")
        elif suffix in IMAGES:
            blind.add(f"{label}（纯图像）")

    for term, _ in queries:
        hits = hits_by_term[term]
        if hits:
            limit_note = f"（仅列前 {args.limit} 处）" if len(hits) > args.limit else ""
            print(f"「{term}」命中 {len(hits)} 处{limit_note}：")
            for hit in hits[: args.limit]:
                print(f"  {hit}")
        else:
            print(f"「{term}」未命中可见文字层。")
    if blind:
        ordered = sorted(blind)
        suffix_more = " 等" if len(ordered) > 25 else ""
        print(f"未覆盖的视觉盲区（无文字层可搜，不代表原件不存在）：{'；'.join(ordered[:25])}{suffix_more}")


def cmd_page(args: argparse.Namespace) -> None:
    path = Path(args.file)
    if not path.is_file():
        raise LookError(f"文件不存在：{path}")
    suffix = path.suffix.lower()
    if suffix in WORD:
        doc = docx.Document(str(path))
        out: list[str] = []
        for idx, para in enumerate(doc.paragraphs, 1):
            if para.text.strip():
                out.append(f"[paragraph:{idx}] {para.text}")
        for t_idx, table in enumerate(doc.tables, 1):
            for r_idx, row in enumerate(table.rows, 1):
                cells = [f"C{c_idx}={_flat(cell.text, 120)}" for c_idx, cell in enumerate(row.cells, 1) if cell.text.strip()]
                if cells:
                    out.append(f"[table:{t_idx}:R{r_idx}] " + " | ".join(cells))
        body = "\n".join(out)
        chunk = body[args.offset : args.offset + BUDGET]
        print(f"{path.name} Word 正文与表格（显示 {args.offset}..{args.offset + len(chunk)} / 共 {len(body)} 字）：")
        print(chunk or "（空）")
        if args.offset + len(chunk) < len(body):
            print(f"未显示后续 {len(body) - args.offset - len(chunk)} 字：指定 `--offset {args.offset + len(chunk)}` 继续。")
        return
    if suffix not in PDF:
        raise LookError(f"`page` 仅支持 PDF 或 DOCX：{path}")
    with fitz.open(path) as doc:
        if not 1 <= args.page <= doc.page_count:
            raise LookError(f"页码超出范围：{args.page}（共 {doc.page_count} 页）")
        page = doc[args.page - 1]
        text = printed_text(page)
        imgs = page.get_image_info()
        print(f"{path.name} 第 {args.page}/{doc.page_count} 页（{page.rect.width:.1f}×{page.rect.height:.1f} pt，图片 {len(imgs)} 张）：")
        for idx, info in enumerate(imgs[:15], 1):
            raw_bbox = info.get("bbox") or (0, 0, 0, 0)
            bbox = (float(raw_bbox[0]), float(raw_bbox[1]), float(raw_bbox[2]), float(raw_bbox[3]))
            print(f"  图片#{idx}：网格 {_grid_square(page.rect, bbox)}，bbox=({bbox[0]:.1f},{bbox[1]:.1f},{bbox[2]:.1f},{bbox[3]:.1f})，源尺寸 {info.get('width')}×{info.get('height')} px")
        if len(imgs) > 15:
            print(f"  …另有 {len(imgs) - 15} 张图片")
        if not text.strip():
            print("（本页无可见文字层，属扫描页或纯图页；请用 `python -m agent.look render` 渲染后看图核对。）")
            return
        chunk = text[args.offset : args.offset + BUDGET]
        print(chunk)
        if args.offset + len(chunk) < len(text):
            print(f"未显示后续 {len(text) - args.offset - len(chunk)} 字：指定 `--offset {args.offset + len(chunk)}` 继续。")


def cmd_pictures(args: argparse.Namespace) -> None:
    path = Path(args.file)
    if not path.is_file():
        raise LookError(f"文件不存在：{path}")
    out_dir = Path(args.extract_dir) if args.extract_dir else None
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
    suffix = path.suffix.lower()
    if suffix in SPREADSHEETS:
        wb = _quiet_load_workbook(path)
        try:
            sheets = [args.sheet] if args.sheet else list(wb.sheetnames)
        finally:
            wb.close()
        total = 0
        for sheet_name in sheets:
            pics = _sheet_pictures(path, sheet_name)
            for idx, ((r1, c1, r2, c2), raw) in enumerate(pics, 1):
                total += 1
                span = f"{_cell_name(r1, c1)}:{_cell_name(r2, c2)}"
                saved_note = ""
                if out_dir is not None and raw:
                    ext = _image_magic_ext(raw)
                    safe_sheet = re.sub(r"[^\w.-]+", "_", sheet_name)[:40] or "sheet"
                    target = out_dir / f"{safe_sheet}-{idx:02d}{ext}"
                    if ext in {".bmp", ".tiff", ".gif", ".webp"}:
                        try:
                            with Image.open(io.BytesIO(raw)) as im:
                                target = out_dir / f"{safe_sheet}-{idx:02d}.png"
                                im.save(target, format="PNG")
                        except Exception:
                            target.write_bytes(raw)
                    else:
                        target.write_bytes(raw)
                    saved_note = f" -> {target}"
                print(f"  工作表「{sheet_name}」图#{idx}：锚点 {span}，{len(raw or b'')} 字节{saved_note}")
        if total == 0:
            print("未发现嵌入图片。")
    elif suffix in PDF:
        with fitz.open(path) as doc:
            pages = [args.page] if args.page else list(range(1, doc.page_count + 1))
            total = 0
            for page_no in pages:
                if not 1 <= page_no <= doc.page_count:
                    raise LookError(f"页码超出范围：{page_no}")
                page = doc[page_no - 1]
                for idx, img in enumerate(page.get_images(full=True), 1):
                    xref = img[0]
                    rects = page.get_image_rects(xref)
                    loc = ", ".join(f"{_grid_square(page.rect, (r.x0, r.y0, r.x1, r.y1))}({r.x0:.0f},{r.y0:.0f},{r.x1:.0f},{r.y1:.0f})" for r in rects[:4]) or "未知区域"
                    extracted = doc.extract_image(xref)
                    raw = extracted.get("image") or b""
                    ext = "." + (extracted.get("ext") or "png")
                    total += 1
                    saved_note = ""
                    if out_dir is not None and raw:
                        target = out_dir / f"page-{page_no:02d}-img-{idx:02d}{ext}"
                        target.write_bytes(raw)
                        saved_note = f" -> {target}"
                    print(f"  第 {page_no} 页 图#{idx}（xref={xref}）：位置 {loc}，{extracted.get('width')}×{extracted.get('height')} px，{len(raw)} 字节{saved_note}")
            if total == 0:
                print("未发现 PDF 内嵌位图。")
    else:
        raise LookError(f"`pictures` 支持工作簿或 PDF：{path}")


def cmd_render(args: argparse.Namespace) -> None:
    path = Path(args.file)
    if not path.is_file() or path.suffix.lower() not in PDF:
        raise LookError(f"`render` 仅支持 PDF 文件（Excel 局部版面请用 documents.excel.visual.render_xlsx_pdf 限定工作表和范围）：{path}")
    with fitz.open(path) as doc:
        if not 1 <= args.page <= doc.page_count:
            raise LookError(f"页码超出范围：{args.page}（共 {doc.page_count} 页）")
        page = doc[args.page - 1]
        clip = None
        if args.clip:
            try:
                coords = [float(part.strip()) for part in args.clip.split(",")]
            except ValueError as exc:
                raise LookError(f"--clip 需要 x0,y0,x1,y1 四个数字：{args.clip}") from exc
            if len(coords) != 4:
                raise LookError(f"--clip 需要 x0,y0,x1,y1 四个数字：{args.clip}")
            clip = fitz.Rect(*coords) & page.rect
            if clip.is_empty:
                raise LookError(f"--clip 区域与页面 {tuple(page.rect)} 无交集")
        bounds = clip or page.rect
        dpi = max(72, min(400, args.dpi))
        scale = min(dpi / 72.0, 3200.0 / max(1.0, bounds.width, bounds.height))
        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=clip, alpha=False)
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        if not args.grid:
            pix.save(str(out))
        else:
            with Image.open(io.BytesIO(pix.tobytes("png"))) as im:
                canvas = im.convert("RGB")
                draw = ImageDraw.Draw(canvas)
                w, h = canvas.size
                for step in range(1, 10):
                    x = round(w * step / 10)
                    y = round(h * step / 10)
                    draw.line([(x, 0), (x, h)], fill=(220, 60, 60), width=1)
                    draw.line([(0, y), (w, y)], fill=(220, 60, 60), width=1)
                for gx in range(10):
                    for gy in range(10):
                        label = f"{chr(65 + gx)}{gy + 1}"
                        draw.text((round(w * gx / 10) + 3, round(h * gy / 10) + 2), label, fill=(200, 30, 30))
                canvas.save(out, format="PNG")
        print(f"已渲染 {path.name} 第 {args.page} 页区域 {tuple(round(v, 1) for v in bounds)} -> {out}（{pix.width}×{pix.height} px）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m agent.look", description="PPAP 只读原件精确查阅工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_outline = sub.add_parser("outline", help="查看工作簿/PDF/Word/图片的整体结构、工作表、扫描页与图片概览")
    p_outline.add_argument("file", help="原件路径")
    p_outline.set_defaults(func=cmd_outline)

    p_cells = sub.add_parser("cells", help="按坐标窗口读取工作簿单元格、合并区域、公式状态、复选框与浮动图标记")
    p_cells.add_argument("file", help="工作簿路径")
    p_cells.add_argument("--sheet", action="append", help="工作表名（可重复，或用 '*' 读全部可见表）")
    p_cells.add_argument("--range", action="append", help="单元格范围，如 A1:M40（可重复）")
    p_cells.add_argument("--rows", type=int, default=80, help="单次最多读取行数（默认 80）")
    p_cells.set_defaults(func=cmd_cells)

    p_scan = sub.add_parser("scan", help="结构化整表列投影、精准判空（区分合并从格与无缓存公式）、唯一值分布与逐行公式/公差核算")
    p_scan.add_argument("file", help="工作簿路径")
    p_scan.add_argument("--sheet", help="工作表名（单工作表可省略）")
    p_scan.add_argument("--range", help="限定扫描范围，如 A4:P250")
    p_scan.add_argument("--columns", help="列投影，如 A,B,E,H:L")
    p_scan.add_argument("--empty", help="统计指定列的真空白、合并从格、无缓存公式与图片覆盖行，如 A,E,L")
    p_scan.add_argument("--distinct", help="统计指定列的唯一值分布及出现行，如 C,G")
    p_scan.add_argument("--where", action="append", help="行过滤条件（可重复），如 'C=尺寸'、'A!=备注' 或 'B~=^OP\\d+'")
    p_scan.add_argument("--check", action="append", help="逐行数值等式/不等式核算（可重复），如 'E * H * K = L' 或 'I >= 1.33'")
    p_scan.add_argument("--rows", type=int, default=200, help="列投影最多输出非空行数（默认 200）")
    p_scan.set_defaults(func=cmd_scan)

    p_find = sub.add_parser("find", help="在单个文件或 files/ 目录中检索关键词，同时列出无法文字检索的扫描/图像盲区")
    p_find.add_argument("target", help="文件路径、目录路径或 '*'")
    p_find.add_argument("text", nargs="+", help="一个或多个检索词")
    p_find.add_argument("--sheet", help="限定单个工作表")
    p_find.add_argument("--limit", type=int, default=25, help="每个词最多展示条数（默认 25）")
    p_find.set_defaults(func=cmd_find)

    p_page = sub.add_parser("page", help="读取 PDF 指定页（与宿主一致的可见文字层）或 Word 段落与表格")
    p_page.add_argument("file", help="PDF 或 DOCX 文件路径")
    p_page.add_argument("page", nargs="?", type=int, default=1, help="PDF 页码（从 1 开始）")
    p_page.add_argument("--offset", type=int, default=0, help="字符偏移量")
    p_page.set_defaults(func=cmd_page)

    p_pics = sub.add_parser("pictures", help="列出或导出工作簿/PDF 内嵌图片、印章、签名及锚点坐标")
    p_pics.add_argument("file", help="工作簿或 PDF 路径")
    p_pics.add_argument("--sheet", help="限定工作表名")
    p_pics.add_argument("--page", type=int, help="限定 PDF 页码")
    p_pics.add_argument("--extract-dir", help="将图片导出到该目录")
    p_pics.set_defaults(func=cmd_pictures)

    p_render = sub.add_parser("render", help="将 PDF 指定页或裁剪框渲染为 PNG（可选 10×10 定位网格）")
    p_render.add_argument("file", help="PDF 文件路径")
    p_render.add_argument("--page", type=int, default=1, help="页码（从 1 开始）")
    p_render.add_argument("--dpi", type=int, default=150, help="渲染 DPI（72–400，默认 150）")
    p_render.add_argument("--clip", help="PDF 点坐标裁剪区域 x0,y0,x1,y1")
    p_render.add_argument("--grid", action="store_true", help="叠加 A1..J10 定位网格")
    p_render.add_argument("-o", "--out", required=True, help="输出 PNG 路径")
    p_render.set_defaults(func=cmd_render)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except LookError as exc:
        print(f"look 错误：{exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
