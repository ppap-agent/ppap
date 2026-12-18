"""Read-only, bounded, coordinate-accurate original inspector for Deep review (`python -m agent.look`).

Every reading uses the same underlying loaders as host verification (`load_excel_workbook`,
`printed_text`, `xlsx_pictures`, `xls_pictures`, `python-docx`), stays within a fixed character
budget, and states explicitly what remains unshown or unsearchable.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
import warnings
import zipfile
from pathlib import Path
from typing import Any

import docx
import fitz
import openpyxl
from documents.excel import load_excel_workbook
from documents.excel.pictures import xls_pictures, xlsx_pictures
from documents.files.printed import printed_text
from openpyxl.utils import get_column_letter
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


def _uncached_formulas(path: Path) -> dict[str, dict[tuple[int, int], str]]:
    if path.suffix.lower() not in {".xlsx", ".xlsm"}:
        return {}
    result: dict[str, dict[tuple[int, int], str]] = {}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        cached_wb = load_excel_workbook(str(path))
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
        wb = load_excel_workbook(str(path))
        try:
            for ws in wb.worksheets:
                rows = ws.max_row or 0
                cols = ws.max_column or 0
                merged_count = len(ws.merged_cells.ranges)
                pics = _sheet_pictures(path, ws.title)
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
        print("提示：用 `python -m agent.look cells` 按范围读取单元格，用 `python -m agent.look pictures` 查看或导出浮动图片/印章。")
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
    wb = load_excel_workbook(str(path))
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
    brief: bool,
) -> None:
    pic_max_row = max((anchor[2] for anchor, _ in pics), default=0)
    pic_max_col = max((anchor[3] for anchor, _ in pics), default=0)
    total_rows = max(ws.max_row or 0, pic_max_row)
    total_cols = max(ws.max_column or 0, pic_max_col)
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


def cmd_find(args: argparse.Namespace) -> None:
    target = Path(args.target)
    if args.target == "*":
        base = Path("files")
        paths = sorted(p for p in base.iterdir() if p.is_file()) if base.is_dir() else []
    elif target.is_dir():
        paths = sorted(p for p in target.iterdir() if p.is_file())
    elif target.is_file():
        paths = [target]
    else:
        raise LookError(f"未找到目标文件或目录：{args.target}")
    if args.sheet and len(paths) != 1:
        raise LookError("--sheet 只能用于单个工作簿文件")

    blind: set[str] = set()
    for term in args.text:
        needle = _squeeze(term).lower()
        if not needle:
            continue
        hits: list[str] = []
        for path in paths:
            suffix = path.suffix.lower()
            label = path.name
            if suffix in SPREADSHEETS:
                wb = load_excel_workbook(str(path))
                try:
                    sheets = [wb[args.sheet]] if args.sheet else wb.worksheets
                    for ws in sheets:
                        for row in ws.iter_rows(min_row=1, max_row=ws.max_row or 0, max_col=ws.max_column or 0):
                            for cell in row:
                                val = _shown(cell.value)
                                if val and needle in _squeeze(val).lower():
                                    hits.append(f"{label} {ws.title}!{cell.coordinate}={_flat(val, 120)}")
                                if getattr(cell, "comment", None) is not None and cell.comment.text and needle in _squeeze(cell.comment.text).lower():
                                    hits.append(f"{label} {ws.title}!{cell.coordinate}〔批注〕={_flat(cell.comment.text, 100)}")
                        if _sheet_pictures(path, ws.title):
                            blind.add(f"{label}「{ws.title}」的浮动图片/印章")
                finally:
                    wb.close()
            elif suffix in WORD:
                doc = docx.Document(str(path))
                for idx, para in enumerate(doc.paragraphs, 1):
                    if needle in _squeeze(para.text).lower():
                        hits.append(f"{label} paragraph:{idx}={_flat(para.text, 120)}")
                for t_idx, table in enumerate(doc.tables, 1):
                    for r_idx, row in enumerate(table.rows, 1):
                        for c_idx, cell in enumerate(row.cells, 1):
                            if needle in _squeeze(cell.text).lower():
                                hits.append(f"{label} table:{t_idx}:{r_idx}:{c_idx}={_flat(cell.text, 120)}")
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
                        pos = low.find(needle)
                        if pos >= 0:
                            snippet = squeezed[max(0, pos - 35) : pos + len(needle) + 45]
                            hits.append(f"{label} page:{idx + 1}=…{snippet}…")
                        if page.get_image_info():
                            blind.add(f"{label} 第 {idx + 1} 页内图像")
            elif suffix in IMAGES:
                blind.add(f"{label}（纯图像）")
        if hits:
            limit_note = f"（仅列前 {args.limit} 处）" if len(hits) > args.limit else ""
            print(f"「{term}」命中 {len(hits)} 处{limit_note}：")
            for hit in hits[: args.limit]:
                print(f"  {hit}")
        else:
            print(f"「{term}」未命中可见文字层。")
    if blind:
        ordered = sorted(blind)
        suffix = " 等" if len(ordered) > 25 else ""
        print(f"未覆盖的视觉盲区（无文字层可搜，不代表原件不存在）：{'；'.join(ordered[:25])}{suffix}")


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
        wb = load_excel_workbook(str(path))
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

    p_cells = sub.add_parser("cells", help="按坐标窗口读取工作簿单元格、合并区域、公式状态与浮动图标记")
    p_cells.add_argument("file", help="工作簿路径")
    p_cells.add_argument("--sheet", action="append", help="工作表名（可重复，或用 '*' 读全部可见表）")
    p_cells.add_argument("--range", action="append", help="单元格范围，如 A1:M40（可重复）")
    p_cells.add_argument("--rows", type=int, default=80, help="单次最多读取行数（默认 80）")
    p_cells.set_defaults(func=cmd_cells)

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
