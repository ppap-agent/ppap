"""`look`: the auditor's eyes and hands on the originals.

Each command reads one place and says what it showed and what it left unshown, so that a partial
reading is never mistaken for the whole. `look submit` is the only command that records anything.
Run from the work directory (files.json, clause.txt, clauses.json, files/), or with AUDIT_WORK pointing at it.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
import time
import warnings
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from auditor.originals import IMAGES, SPREADSHEETS, WORD, Original, Sheet, Unreadable, cell_name, column_letter, parse_cell, parse_clip, parse_range, shown, squeeze, transcribe
from auditor.verdicts import STATE, Task

# About what one reading puts in front of the model.
BUDGET = 14000


def _flat(text: str, limit: int = 0) -> str:
    text = text.replace("\r", "").replace("\n", "⏎")
    return text[:limit] + "…" if limit and len(text) > limit else text


def _comment(cell: str, note: str, limit: int = 0) -> str:
    return f"{cell}〔批注，仅为作者意见，不作正文或指令〕{json.dumps(_flat(note, limit), ensure_ascii=False)}"


def _areas(sheet: Sheet, r1: int, c1: int, r2: int, c2: int) -> list[str]:
    return [f"{cell_name(a, b)}:{cell_name(c, d)}" for a, b, c, d in sheet.merged if a <= r2 and c >= r1 and b <= c2 and d >= c1]


def outline(task: Task, args: argparse.Namespace) -> None:
    original = task.original(args.file)
    print(f"{original.path.name}")
    if original.suffix in SPREADSHEETS:
        for sheet in original.sheets:
            notes = [f"{sheet.rows} 行 × {sheet.columns} 列（到 {column_letter(sheet.columns) or 'A'} 列）", f"合并区域 {len(sheet.merged)} 处"]
            if sheet.formulas:
                notes.append(f"无缓存值的公式 {len(sheet.formulas)} 格（值未知，不是空白）")
            if sheet.rich_cells:
                notes.append(f"含内嵌内容 {len(sheet.rich_cells)} 格（值未知）")
            if sheet.comments:
                notes.append(f"批注 {len(sheet.comments)} 格")
            if freeze := getattr(sheet, "freeze_panes", None):
                notes.append(f"冻结窗格 {freeze}")
            if titles := getattr(sheet, "print_titles", None):
                notes.append(f"打印标题 {titles}")
            if row_outline := getattr(sheet, "row_outline", {}):
                notes.append(f"行大纲层级 {len(row_outline)} 行（最高 L{max(row_outline.values())}）")
            if indents := getattr(sheet, "indents", {}):
                notes.append(f"缩进单元格 {len(indents)} 格")
            if sheet.hidden:
                notes.append("隐藏的工作表")
            print(f"  工作表「{sheet.name}」：{'，'.join(notes)}")
        _drawings(original, brief=True)
        if any(sheet.rich_cells for sheet in original.sheets):
            print("用 look pictures 列出图片，位置未知的图片不能按顺序对应到单元格。")
        else:
            print("表格的图形、图章、签名不在单元格里：用 look pictures 列出，用 look render 看整页。")
    elif original.suffix in WORD:
        filled = sum(1 for text in original.paragraphs if text.strip())
        print(f"  段落 {len(original.paragraphs)} 段（有内容 {filled} 段）")
        for number, table in enumerate(original.tables, 1):
            print(f"  表 {number}：{len(table)} 行 × {max((len(row) for row in table), default=0)} 列")
        _drawings(original, brief=True)
    elif original.suffix in IMAGES:
        print("  图片文件：没有文字层。用 look render 查看，用 look ocr 辅助转写。")
    else:
        scans = [page for page in range(1, original.pages + 1) if not original.page_text(page).strip()]
        print(f"  共 {original.pages} 页；有文字层 {original.pages - len(scans)} 页，扫描页（无文字层）{len(scans)} 页")
        if scans:
            print(f"  扫描页：{_ranges(scans)}。扫描页要 look render 看图，或 look ocr 辅助转写。")
        for page in range(1, original.pages + 1):
            text = original.page_text(page).strip()
            tables = "、".join(f"{len(table['rows'])} 行 × {max((len(row) for row in table['rows']), default=0)} 列" for table in original.page_tables(page))
            notes = [f"{len(text)} 字" if text else "扫描页", f"表格 {tables}" if tables else "没有识别出表格", f"图片 {len(original.page_pictures(page))} 张"]
            print(f"  第 {page} 页：{'，'.join(notes)}。{_flat(text, 60)}")
        print("look page 按表格的行列读一页；页上的图片（图章、签名、勾选框、贴图的尺寸）用 look pictures 列出。")


def _ranges(numbers: list[int]) -> str:
    spans: list[str] = []
    start = last = numbers[0]
    for number in [*numbers[1:], numbers[-1] + 2]:
        if number != last + 1:
            spans.append(str(start) if start == last else f"{start}–{last}")
            start = number
        last = number
    return "、".join(spans)


def cells(task: Task, args: argparse.Namespace) -> None:
    original = task.original(args.file)
    wanted = args.sheet or []
    if not wanted and len(original.sheets) > 1:
        raise Unreadable(f"请用 --sheet 指定工作表：{'、'.join(sheet.name for sheet in original.sheets)}")
    # Several sheets, or every sheet (*), in one reading: a workbook of one form per sheet is read across, not sheet by sheet.
    sheets = [sheet for sheet in original.sheets if not sheet.hidden or len(original.sheets) == 1] if "*" in wanted else [original.sheet(name) for name in wanted] or [original.sheets[0]]
    areas = args.range or [None]
    try:
        drawn = [item for item in original.drawings[0] if item.get("cell")]
    except Unreadable:
        drawn = []
    drawn += [{**control, "control": True} for control in original.controls]
    several = len(sheets) * len(areas) > 1
    budget = max(600, BUDGET * 3 // (len(sheets) * len(areas))) if several else BUDGET
    for sheet in sheets:
        for area in areas:
            _cells(task, args, original, sheet, area, [item for item in drawn if item.get("sheet") == sheet.name], budget, several)
    if several:
        print("几张表、几块区域一起读时每块只列内容；要看某一块的合并区域和未显示的部分，单独读那一块。")


def _cells(task: Task, args: argparse.Namespace, original: Original, sheet: Any, area: str | None, drawn: list[dict[str, Any]], budget: int, brief: bool = False) -> None:
    if not sheet.rows and not drawn:
        task.saw(args.file, kind="empty_sheet", sheet=sheet.name)
        print(f"工作表「{sheet.name}」的单元格没有内容（图形和图片另见 look pictures）。")
        return
    # A picture sits in a cell as much as a value does: a cell that holds only a symbol is not an empty cell.
    bounds = [parse_range(item.get("range") or item["cell"]) for item in drawn]
    rows = max(sheet.rows, max((box[2] for box in bounds), default=0))
    columns = max(sheet.columns, max((box[3] for box in bounds), default=0))
    r1, c1, r2, c2 = parse_range(area) if area else (1, 1, rows, columns)
    r2, c2 = min(r2, rows), min(c2, columns)
    if r1 > r2 or c1 > c2:
        print(f"「{sheet.name}」{area}：在本表之外（本表共 {sheet.rows} 行 {sheet.columns} 列）")
        return
    pictures: dict[tuple[int, int], list[str]] = {}
    covered_rows: set[int] = set()
    for item, (ir1, ic1, ir2, ic2) in zip(drawn, bounds):
        if ir1 <= r2 and ir2 >= r1 and ic1 <= c2 and ic2 >= c1:
            at = (max(r1, ir1), max(c1, ic1))
            marker = _control(item) if item.get("control") else _pictured(original, item, anchored_outside=at != (ir1, ic1))
            pictures.setdefault(at, []).append(marker)
            covered_rows.update(range(max(r1, ir1), min(r2, ir2) + 1))
    row_outline: dict[int, int] = getattr(sheet, "row_outline", {})
    indents: dict[tuple[int, int], int] = getattr(sheet, "indents", {})
    lines: list[str] = []
    blank: list[int] = []
    used, row = 0, r1
    while row <= r2 and row - r1 < args.rows:
        parts = []
        continuation = row in covered_rows
        for column in range(c1, c2 + 1):
            if note := sheet.comments.get((row, column)):
                parts.append(_comment(cell_name(row, column), note))
            shown_here = "".join(pictures.get((row, column), []))
            anchor = sheet.anchor(row, column)
            if anchor != (row, column) and (row, column) != (max(r1, anchor[0]), max(c1, anchor[1])):
                continuation |= sheet.occupied(anchor)
                if shown_here:
                    parts.append(f"{cell_name(row, column)}={shown_here}")
                continue
            value = ""
            if anchor in sheet.values:
                value = _flat(shown(sheet.values[anchor]))
            elif anchor in sheet.formulas:
                value = f"〔公式无缓存值，值未知：{_flat(sheet.formulas[anchor], 60)}〕"
            elif anchor in sheet.rich_cells:
                value = "〔单元格含内嵌内容，值未知〕"
            if value or shown_here:
                origin = f"〔合并自 {cell_name(*anchor)}〕" if anchor != (row, column) else ""
                indent_note = f"〔缩进{indents[anchor]}〕" if anchor in indents else ""
                parts.append(f"{cell_name(row, column)}={origin}{indent_note}{value}{shown_here}")
        prefix = f"〔大纲L{row_outline[row]}〕 " if parts and row in row_outline else ""
        line = prefix + " | ".join(parts)
        if used and used + len(line) > budget:
            break
        if parts:
            if blank:
                lines.append(f"（第 {_ranges(blank)} 行在所选列内为空）")
                blank = []
            lines.append(line)
            used += len(line)
        elif not continuation:
            blank.append(row)
        row += 1
    if blank:
        lines.append(f"（第 {_ranges(blank)} 行在所选列内为空）")
    last = row - 1
    if brief:
        # One line for a small block, so the same block of thirty sheets reads as thirty lines.
        cut = f"〔只到第 {last} 行〕" if last < r2 else ""
        if len(lines) <= 1:
            print(f"「{sheet.name}」{cell_name(r1, c1)}:{cell_name(last, c2)}　{lines[0] if lines else '（空）'}{cut}")
        else:
            print(f"「{sheet.name}」{cell_name(r1, c1)}:{cell_name(last, c2)}{cut}\n" + "\n".join(f"  {line}" for line in lines))
        task.saw(args.file, kind="cells", sheet=sheet.name, area=[r1, c1, last, c2])
        return
    print(f"「{sheet.name}」{cell_name(r1, c1)}:{cell_name(last, c2)}（本表共 {sheet.rows} 行 {sheet.columns} 列）")
    print("\n".join(lines))
    if merged := _areas(sheet, r1, c1, last, c2):
        print(f"合并区域（值只写在左上角，整块同值）：{'、'.join(merged[:60])}{' 等' if len(merged) > 60 else ''}")
    here = [marker for at, markers in pictures.items() if r1 <= at[0] <= last and c1 <= at[1] <= c2 for marker in markers]
    if any(marker.startswith("〔图") for marker in here):
        print("〔图 …〕是放在那一格上的图片（符号、图章、签名）：格里有图就不是空格，图上是什么用 look picture 看。")
    if any(not marker.startswith("〔图") for marker in here):
        print("〔复选框 …〕〔选项按钮 …〕是放在那一格上的表单控件，勾没勾是从文件里直接读出的；控件旁边的选项文字通常在右边的格里。")
    unshown = []
    if last < r2:
        unshown.append(f"第 {last + 1}–{r2} 行。继续：look cells {args.file!r} --sheet {sheet.name!r} --range {cell_name(last + 1, c1)}:{cell_name(r2, c2)}")
    if area and (r1 > 1 or r2 < sheet.rows or c1 > 1 or c2 < sheet.columns):
        unshown.append("所选区域之外的行列")
    print("未显示：" + "；".join(unshown) if unshown else "本表的单元格内容已全部显示。")
    task.saw(args.file, kind="cells", sheet=sheet.name, area=[r1, c1, last, c2])


def _hits(task: Task, name: str, needle: str, blind: set[str], only: str | None = None) -> list[str]:
    original = task.original(name)
    label = original.path.name
    hits: list[str] = []
    if original.suffix in SPREADSHEETS:
        for sheet in [original.sheet(only)] if only else original.sheets:
            hits += [f"{label} {sheet.name}!{cell_name(*key)}={_flat(shown(value), 120)}" for key, value in sorted(sheet.values.items()) if needle in squeeze(shown(value)).lower()]
            hits += [f"{label} {sheet.name}!{_comment(cell_name(*key), note, 120)}" for key, note in sorted(sheet.comments.items()) if needle in squeeze(note).lower()]
        try:
            shapes = [shape for shape in original.drawings[1] if not only or shape["sheet"] == only]
            hits += [f"{label} 图形文字（{shape['sheet']} {shape['cell']} 附近）：{_flat(shape['text'], 120)}" for shape in shapes if needle in squeeze(shape.get("text") or "").lower()]
        except Unreadable:
            pass
    elif original.suffix in WORD:
        hits += [f"{label} paragraph:{number}：{_flat(text, 120)}" for number, text in enumerate(original.paragraphs, 1) if needle in squeeze(text).lower()]
        hits += [
            f"{label} table:{t}:{r}:{c}：{_flat(text, 120)}"
            for t, table in enumerate(original.tables, 1)
            for r, row in enumerate(table, 1)
            for c, text in enumerate(row, 1)
            if needle in squeeze(text).lower()
        ]
    elif original.suffix in IMAGES:
        blind.add(f"{label}（图片）")
    else:
        for page in range(1, original.pages + 1):
            text = original.page_text(page)
            if not text.strip():
                read = original.transcription(page)
                if read and needle in squeeze(read).lower():
                    hits.append(f"{label} page:{page}（扫描页，转写里有，须看图确认）")
                else:
                    blind.add(f"{label} 第 {page} 页（扫描）")
                continue
            cells = [
                f"{label} page:{page} 表{t} 行{r} 列{c}：{_flat(cell, 120)}"
                for t, table in enumerate(original.page_tables(page), 1)
                for r, row in enumerate(table["rows"], 1)
                for c, cell in enumerate(row, 1)
                if needle in squeeze(cell).lower()
            ]
            if cells:
                hits += cells
            elif needle in (squeezed := squeeze(text).lower()):
                at = squeezed.index(needle)
                hits.append(f"{label} page:{page}：…{squeeze(text)[max(0, at - 30) : at + len(needle) + 30]}…")
            if original.page_pictures(page):
                blind.add(f"{label} 第 {page} 页的图片")
    return hits


def find(task: Task, args: argparse.Namespace) -> None:
    names = list(task.files) if args.file == "*" else [args.file]
    if args.sheet and args.file == "*":
        raise Unreadable("--sheet 只能用在一份文件上")
    blind: set[str] = set()
    missed: list[str] = []
    for text in args.text:
        needle = squeeze(text).lower()
        if not needle:
            continue
        hits: list[str] = []
        for name in names:
            try:
                hits += _hits(task, name, needle, blind, args.sheet)
                # A search of one sheet is not a search of the file: only the whole-file search can be declared.
                if not args.sheet:
                    task.saw(name, kind="find", text=text)
            except Unreadable as error:
                blind.add(f"{name}（{error}）")
        if not hits:
            missed.append(text)
            continue
        print(f"「{text}」{len(hits)} 处" + ("（只列前 25 处；缩小到一份文件或换更长的词）" if len(hits) > 25 else ""))
        print("\n".join(f"  {hit}" for hit in hits[:25]))
    if missed:
        print(f"没有命中：{'、'.join(missed)}")
    if blind:
        listed = sorted(blind)
        print(f"查不到的范围（没有文字可查，不代表不存在）：{'；'.join(listed[:30])}{' 等' if len(listed) > 30 else ''}")
    print("图片、图章和扫描页里的字查不到；没有命中不等于原件里没有。")


def _square(original: Original, page: int, rect: tuple[float, float, float, float]) -> str:
    """Where a rectangle sits on the page, in the squares look render --grid draws."""
    area = original.page_rect(page)
    x, y = (rect[0] + rect[2]) / 2 / area.width, (rect[1] + rect[3]) / 2 / area.height
    return f"{chr(65 + min(9, max(0, int(x * 10))))}{min(10, max(1, int(y * 10) + 1))}"


def _control(item: dict[str, Any]) -> str:
    """A check box or option button as it is shown inside a reading."""
    return f"〔{item['kind']}：{item['ticked']}{'，' + _flat(item['text'], 40) if item.get('text') else ''}〕"


def _picture_size(item: dict[str, Any]) -> str:
    return "".join(f"，页内外框 {w:.4g}×{h:.4g} pt（{w / h:.4g}:1），源图 {px}×{py} px（{px / py:.4g}:1）" for w, h, px, py in item.get("sizes", ()))


def _pictured(original: Original, item: dict[str, Any], *, anchored_outside: bool = False) -> str:
    """A picture as it is shown inside a reading: its name, covered span, and when already made, its transcription."""
    read = original.picture_reading(item["name"])
    span = item.get("range")
    cell = item.get("cell")
    coverage = ""
    if span and span != cell:
        coverage = f"，锚于 {cell}，覆盖 {span}" if anchored_outside and cell else f"，覆盖 {span}"
    transcription = f"，转写（可能有错，关键内容看图）：{_flat(read, 90)}" if read else ""
    return f"〔图 {item['name']}{coverage}{_picture_size(item)}{transcription}〕"


def page(task: Task, args: argparse.Namespace) -> None:
    original = task.original(args.file)
    text = original.page_text(args.page)
    if not text.strip():
        print(f"第 {args.page} 页没有文字层（扫描页或图片）。用 look render 看图；look ocr 给出转写，帮你知道这页写了什么、在哪。")
        if read := original.transcription(args.page):
            print(f"这一页已有的转写（视觉模型读的，可能有错字，关键内容要看图确认）：\n{read[:BUDGET]}")
        return
    tables = original.page_tables(args.page)
    if args.raw or not tables:
        part = text[args.offset : args.offset + BUDGET]
        print(f"{original.path.name} page:{args.page}（共 {original.pages} 页，本页 {len(text)} 字，文字层原顺序）")
        print(part)
        rest = len(text) - args.offset - len(part)
        if part and args.offset >= 0:
            task.saw(args.file, kind="text_slice", page=args.page, start=args.offset, end=args.offset + len(part), total=len(text))
        print(
            f"未显示：本页还有 {rest} 字。继续：look page {args.file!r} {args.page} --raw --offset {args.offset + len(part)}"
            if rest > 0
            else "已经显示至本页文字层末尾；整页覆盖须从开头读到这里。文字顺序不等于表格行序，行列关系要对照 look render 的页面图。"
        )
        return
    placed: dict[tuple[int, int, int], list[dict[str, Any]]] = {}
    loose = []
    for item in original.page_pictures(args.page):
        if item["cell"]:
            placed.setdefault(item["cell"], []).append(item)
        else:
            loose.append(item)
    print(f"{original.path.name} page:{args.page}（共 {original.pages} 页）。表格按列号=内容显示。缺列号可能是空白、合并或错位，判漏填前核对原图。〔图 名称〕表示格内图片。")
    used, whole = 0, not args.table and args.start == 1
    for index, table in enumerate(tables, 1):
        if args.table and index != args.table:
            continue
        rows = table["rows"]
        spans = original.spanning_cells(args.page, table)
        print(f"表 {index}：{len(rows)} 行 × {max((len(row) for row in rows), default=0)} 列")
        if spans:
            print("跨行格的全文列在首行。同行印字只说明位置，未单列数值不能证明该行漏填。")
        blank: list[int] = []
        number = args.start if args.table == index else 1
        while number <= len(rows):
            cells = {column: [_flat(cell)] for column, cell in enumerate(rows[number - 1], 1) if cell}
            for column, hint in spans.get(number, {}).items():
                cells.setdefault(column, []).append(hint)
            for (t, r, column), images in placed.items():
                if (t, r) == (index, number):
                    cells.setdefault(column, []).extend(_pictured(original, item) for item in images)
            parts = [f"{column}={' '.join(texts)}" for column, texts in sorted(cells.items())]
            line = f"行{number} | " + " | ".join(parts)
            if used and used + len(line) > BUDGET:
                break
            if parts:
                if blank:
                    print(f"（行 {_ranges(blank)} 为空）")
                    blank = []
                print(line)
                used += len(line)
            else:
                blank.append(number)
            number += 1
        if blank:
            print(f"（行 {_ranges(blank)} 为空）")
        if number <= len(rows):
            whole = False
            print(f"未显示：表 {index} 的行 {number}–{len(rows)} 以及之后的内容。继续：look page {args.file!r} {args.page} --table {index} --start {number}")
            break
    else:
        if outside := original.page_outside(args.page):
            print(f"表外文字：\n{outside[:3000]}")
            whole = whole and len(outside) <= 3000
        if loose:
            print("表外图片：" + "、".join(f"{_pictured(original, item)}（网格 {_square(original, args.page, item['rect'])}）" for item in loose))
        if whole:
            task.saw(args.file, kind="page", page=args.page)
            print("本页的表格和表外文字已全部显示。合并的格只在左上角有内容；表格线画得不规整时行列可能错位，拿不准就 look render 看页面图。图片里的内容要看图。")
        else:
            print(f"只显示了一部分；整页读完才能声明查过 page:{args.page}。")


def paragraphs(task: Task, args: argparse.Namespace) -> None:
    original = task.original(args.file)
    total, used, number = len(original.paragraphs), 0, args.start
    while number <= total and used < BUDGET:
        if text := original.paragraphs[number - 1].strip():
            print(f"paragraph:{number} {text}")
            used += len(text)
        number += 1
    task.saw(args.file, kind="paragraphs", start=args.start, end=number - 1)
    print(f"未显示：第 {number}–{total} 段。继续：look paragraphs {args.file!r} --start {number}" if number <= total else f"共 {total} 段，已全部显示（空段略去）。表格另用 look table。")


def table(task: Task, args: argparse.Namespace) -> None:
    original = task.original(args.file)
    if not 1 <= args.table <= len(original.tables):
        raise Unreadable(f"{original.path.name} 没有表 {args.table}（共 {len(original.tables)} 张表）")
    rows, used, number = original.tables[args.table - 1], 0, args.start
    while number <= len(rows) and used < BUDGET:
        line = " | ".join(f"table:{args.table}:{number}:{column}={_flat(text)}" for column, text in enumerate(rows[number - 1], 1) if text.strip())
        print(line or f"（第 {number} 行为空）")
        used += len(line)
        number += 1
    task.saw(args.file, kind="table", table=args.table, start=args.start, end=number - 1)
    print(
        f"未显示：第 {number}–{len(rows)} 行。继续：look table {args.file!r} {args.table} --start {number}"
        if number <= len(rows)
        else f"表 {args.table} 共 {len(rows)} 行，已全部显示。合并的格在每个位置重复同一内容。"
    )


def _drawings(original: Original, brief: bool = False) -> None:
    try:
        pictures, shapes = original.drawings
    except Unreadable as error:
        if not brief:
            raise
        print(f"  {error}")
        return
    controls = original.controls
    if brief:
        boxes = f"，复选框等表单控件 {len(controls)} 个（look cells 在所在格里标出勾没勾）" if controls else ""
        print(f"  内嵌图片 {len(pictures)} 张，绘制的图形 {sum(1 for shape in shapes if shape['kind'] == '图形')} 个、连线 {sum(1 for shape in shapes if shape['kind'] == '连线')} 条{boxes}")
        return
    print(f"{original.path.name}：内嵌图片 {len(pictures)} 张")
    for item in pictures:
        if "rect" in item:
            at = f"第 {item['page']} 页 " + (f"表{item['cell'][0]} 行{item['cell'][1]} 列{item['cell'][2]}" if item["cell"] else "表外") + f"，网格 {_square(original, item['page'], item['rect'])}"
            print(f"  image:{item['name']}  位置：{at}{_picture_size(item)}")
        else:
            place = item.get("range") or item.get("cell") or ""
            print(f"  image:{item['name']}  位置：{(item['sheet'] + ' ' + place).strip() if item['sheet'] else '未知'}")
    drawn = [shape for shape in shapes if shape["kind"] == "图形"]
    print(f"绘制的图形 {len(drawn)} 个，连线 {len(shapes) - len(drawn)} 条")
    for shape in drawn[:200]:
        place = shape.get("range") or shape.get("cell") or ""
        print(f"  {shape['sheet']} {place} 附近：{shape.get('shape') or '图形'}　文字：{_flat(shape.get('text') or '', 80) or '（无）'}")
    if controls:
        print(f"表单控件 {len(controls)} 个（勾没勾从文件里直接读出）")
        for control in controls[:200]:
            print(f"  {control['sheet']} {control['cell']}：{_control(control)}")
    print("图片用 look picture 取出后查看；图形的形状和位置关系用 look render 看整页。")


def pictures(task: Task, args: argparse.Namespace) -> None:
    _drawings(task.original(args.file))
    task.saw(args.file, kind="pictures")


def picture(task: Task, args: argparse.Namespace) -> None:
    original = task.original(args.file)
    placed = {item["name"]: item for item in original.drawings[0]}
    for given in args.name:
        name = original.picture_name(given.removeprefix("image:"))
        out = original.picture(name)
        task.saw(args.file, kind="image", name=name)
        if size := _picture_size(placed[name]):
            print(f"PDF 页内裁片{size}。裁片保留页面遮挡与缩放。")
        print(f"已取出：{out}（用读取工具查看这张图）。引用位置写 image:{name}")


def render(task: Task, args: argparse.Namespace) -> None:
    original = task.original(args.file)
    clip = parse_clip(args.clip)
    if args.range and not args.sheet:
        if original.suffix not in SPREADSHEETS or len(original.sheets) != 1:
            raise Unreadable("--range 是表格文件里的单元格区域，要同时用 --sheet 指定工作表")
        args.sheet = original.sheets[0].name
    if args.sheet:
        # One worksheet's own pages, or one cell range on a page: pictures, stamps and drawn shapes where the original puts them.
        out = original.render(args.page, args.dpi or (260 if args.range else 110), clip, grid=args.grid, sheet=args.sheet, area=args.range)
        _, count = original.sheet_pages(args.sheet, args.range)
        what = f"区域 {args.range}" if args.range else f"共 {count} 页，这是第 {args.page} 页"
        print(f"已渲染：{out}（用读取工具查看这张图）。{original.path.name}「{args.sheet}」{what}{'的局部' if clip else ''}。")
        print("这是排版后的样子，用来看图形、图章、签名和版面；引用单元格内容仍以 look cells 读到的原值为准。看过这张图不等于读过这些单元格。")
        if any(control["sheet"] == args.sheet for control in original.controls):
            print("这张表有复选框等表单控件，单独画一张表时可能画不出来：图上没有方框不等于没勾，勾没勾以 look cells 在所在格里标出的为准。")
        return
    dpi = args.dpi or (220 if clip else 110)
    out = original.render(args.page, dpi, clip, grid=args.grid)
    task.saw(args.file, kind="render", page=args.page, clip=clip, dpi=dpi)
    print(f"已渲染：{out}（用读取工具查看这张图）。{original.path.name} 共 {original.pages} 页，这是第 {args.page} 页{'的局部' if clip else ''}。")
    if original.suffix in SPREADSHEETS:
        print("表格文件也可以只看一张工作表或一块区域：look render 文件 --sheet 工作表名 [--range A1:S10]。")
    if original.suffix in SPREADSHEETS | WORD:
        print("这是 LibreOffice 排版后的页面，用来看图形、图章和版面；引用单元格内容仍以 look cells 读到的原值为准。")
    print("看不清时先加 --grid 画出 A–J × 1–10 的格子，再用 --clip C3:E5 放大那几格，可同时提高 --dpi。")


def ocr(task: Task, args: argparse.Namespace) -> None:
    original = task.original(args.file)
    clip = parse_clip(args.clip)
    if args.picture:
        name = original.picture_name(args.picture.removeprefix("image:"))
        out = original.picture(name)
    else:
        out = original.render(args.page, args.dpi or 200, clip)
    print(transcribe(out, args.ask or ""))
    print(f"——以上是视觉模型对 {out} 的转写，可能有错字（尤其编号里的字母和数字）。它帮你找位置；关键内容放大后自己看图确认，引用时按所见写（seen）。")


def submit(task: Task, args: argparse.Namespace) -> None:
    try:
        verdicts = json.loads(sys.stdin.read() if args.path == "-" else Path(args.path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise Unreadable(f"结论不是合法的 JSON（{type(error).__name__}：{str(error)[:160]}）") from None
    for clause, problems in task.record(verdicts):
        print(f"{clause}：已记录" if not problems else f"{clause}：被退回，没有记录\n  - " + "\n  - ".join(problems))
    status(task, args)


def status(task: Task, _args: argparse.Namespace) -> None:
    recorded = task.recorded()
    upheld = task.upheld() if task.phase == "challenge" else {}
    for clause in task.clauses:
        mark = recorded[clause]["status"] if clause in recorded else "还没有结论"
        if task.phase == "challenge" and clause in recorded:
            mark += "（已改判）" if recorded[clause].get("phase") == "challenge" else "（已维持）" if clause in upheld else "（待质证）"
        print(f"  {clause}：{mark}")
    if task.phase == "challenge":
        waiting = [clause for clause in task.clauses if clause not in upheld and recorded.get(clause, {}).get("phase") != "challenge"]
        print(f"还没有质证的条款：{'、'.join(waiting)}" if waiting else "全部条款都质证过了。")
        return
    missing = [clause for clause in task.clauses if clause not in recorded]
    print(f"还没有结论的条款：{'、'.join(missing)}" if missing else "全部条款都有结论了。")


def note(task: Task, args: argparse.Namespace) -> None:
    problem = task.note(args.topic, args.fact, {"file": args.file, "where": args.where, "quote": args.quote, "seen": args.seen}, section=args.section)
    label = f"（{args.section}）" if args.section else ""
    print(f"没有记下：{problem}" if problem else f"已记入案卷：{args.topic}{label} — {args.fact}")


def notes(task: Task, args: argparse.Namespace) -> None:
    kept = [item for item in task.notes() if (not args.file or item["file"] == task.name(args.file)) and (not args.topic or args.topic in item["topic"] or args.topic in item["fact"])]
    for item in kept:
        sec = f"〔{item['section']}〕" if item.get("section") else ""
        print(f"[{item['file']} {item['where']}]{sec} {item['topic']}：{item['fact']}")
    print(f"案卷里符合的事实 {len(kept)} 条。每条的出处都重新核对过；用到关键事实时仍要自己到出处看一眼。")


# What an auditor may still do in its closing turn, after its reading time is up.
CLOSING = frozenset({"submit", "status", "clause", "uphold"})


def _clock(task: Task) -> None:
    """Tell the auditor how much time is left: a verdict not submitted in time is a clause not audited."""
    if os.environ.get("AUDIT_CLOSING"):
        return
    try:
        left, total = float(os.environ["AUDIT_DEADLINE"]) - time.time(), float(os.environ["AUDIT_SECONDS"])
    except (KeyError, ValueError):
        return
    if task.phase == "read":
        print(f"〔剩余 {max(0, int(left))} 秒〕" if left > total * 0.5 else f"〔剩余 {max(0, int(left))} 秒：现在就把已经读到的事实逐条记入案卷，没记下的等于没读；记完再看别的。〕")
    elif left > total * 0.4:
        print(f"〔剩余 {int(left)} 秒〕")
    else:
        print(f"〔剩余 {max(0, int(left))} 秒：现在就按已经读到的写出结论并提交；还确定不了的要点写 unknown 并说明缺什么。没有提交等于没有审。〕")


def clause(task: Task, args: argparse.Namespace) -> None:
    listed = task.work / "clauses.json"
    document = json.loads(listed.read_text(encoding="utf-8")) if listed.is_file() else {}
    rules = document.get("context", document.get("rules", []))
    if not rules:
        print("这里没有别的条款可查。")
        return
    wanted = [rule for rule in rules if rule["id"] in args.id or rule["id"].rsplit(":", 1)[-1] in args.id]
    if not wanted:
        print("这份文件的条款：" + "、".join(f"{rule['id']}（{rule.get('category') or ''}）" for rule in rules))
        return
    for rule in wanted:
        print(f"条款 {rule['id']}（{rule.get('category') or ''}）：\n{rule['rule_to_check']}\n")
    print("别的条款只用来弄清你这一条引用了什么；你只审任务说明里的那一条。")


_NUMERIC_RE = re.compile(r"^[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?$")


@dataclass(frozen=True)
class _ScanCell:
    where: str
    label: str
    text: str
    state: str  # "value" | "empty" | "unknown" | "graphic"
    detail: str = ""


def _fmt_decimal(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _to_decimal(text: str) -> Decimal | None:
    cleaned = text.strip()
    if not _NUMERIC_RE.fullmatch(cleaned):
        return None
    return Decimal(cleaned.replace(",", ""))


def _col_label(col: int, *, spreadsheet: bool) -> str:
    return column_letter(col) if spreadsheet else f"列{col}"


def _parse_col_id(token: str, *, spreadsheet: bool, max_col: int) -> int:
    raw = token.strip()
    if raw.isdigit():
        col = int(raw)
    elif match := re.fullmatch(r"col(\d+)", raw, re.I):
        col = int(match.group(1))
    elif not spreadsheet and (match := re.fullmatch(r"c(\d+)", raw, re.I)):
        col = int(match.group(1))
    elif re.fullmatch(r"[A-Za-z]{1,3}", raw):
        _, col = parse_cell(f"{raw.upper()}1")
    else:
        hint = "表格写列字母（如 E、AA）或列序号（如 5），不要写单元格坐标；行范围用 --rows 或 --range" if spreadsheet else "PDF/Word 写列号（如 2 或 c2）"
        raise Unreadable(f"列代号写法不对：{raw}（{hint}）")
    if not 1 <= col <= max_col:
        raise Unreadable(f"列 {raw} 超出本表范围（共 {max_col} 列）")
    return col


def _parse_col_list(tokens: list[str] | None, *, spreadsheet: bool, max_col: int) -> list[int]:
    if not tokens:
        return []
    found: list[int] = []
    for item in tokens:
        for part in item.split(","):
            part = part.strip()
            if not part:
                continue
            sep = ":" if ":" in part else ("-" if "-" in part else "")
            if sep:
                left_s, _, right_s = part.partition(sep)
                c1 = _parse_col_id(left_s, spreadsheet=spreadsheet, max_col=max_col)
                c2 = _parse_col_id(right_s, spreadsheet=spreadsheet, max_col=max_col)
                found.extend(range(min(c1, c2), max(c1, c2) + 1))
            else:
                found.append(_parse_col_id(part, spreadsheet=spreadsheet, max_col=max_col))
    return list(dict.fromkeys(found))


def _parse_row_span(spec: str | None, total_rows: int, default_r1: int = 1, default_r2: int | None = None) -> tuple[int, int]:
    end = default_r2 if default_r2 is not None else total_rows
    if not spec:
        r1, r2 = default_r1, end
    else:
        raw = spec.strip().replace("..", ":")
        sep = ":" if ":" in raw else ("-" if "-" in raw else "")
        if sep:
            left_s, _, right_s = raw.partition(sep)
            if not left_s.strip().isdigit() or (right_s.strip() and not right_s.strip().isdigit()):
                raise Unreadable(f"行范围写法不对：{spec}（应如 12:250）")
            r1 = int(left_s.strip())
            r2 = int(right_s.strip()) if right_s.strip() else total_rows
        else:
            if not raw.isdigit():
                raise Unreadable(f"行范围写法不对：{spec}（应如 12:250）")
            r1 = r2 = int(raw)
    if min(r1, r2) < 1 or min(r1, r2) > total_rows:
        raise Unreadable(f"行范围 {spec or f'{r1}:{r2}'} 超出本表（共 {total_rows} 行）")
    return min(r1, r2), min(max(r1, r2), total_rows)


def _compile_where(predicates: list[str] | None, *, spreadsheet: bool, max_col: int) -> tuple[list[int], list[Any]]:
    if not predicates:
        return [], []
    cols: list[int] = []
    checks = []
    for raw in predicates:
        match = re.match(r"^\s*([A-Za-z0-9]+)\s*(!=|!~|=|~)\s*(.*?)\s*$", raw)
        if not match:
            raise Unreadable(f"筛选条件写法不对：{raw}（应如 E=关键、E!=N/A、c2~气密）")
        col = _parse_col_id(match.group(1), spreadsheet=spreadsheet, max_col=max_col)
        op, target = match.group(2), squeeze(match.group(3)).casefold()
        cols.append(col)

        def test(row_cells: dict[int, _ScanCell], col: int = col, op: str = op, target: str = target) -> bool:
            val = squeeze(row_cells[col].text).casefold() if row_cells[col].state == "value" else ""
            if op == "=":
                return val == target
            if op == "!=":
                return val != target
            if op == "~":
                return target in val
            return target not in val

        checks.append(test)
    return list(dict.fromkeys(cols)), checks


def _compile_formula(expr: str, *, spreadsheet: bool, max_col: int, tol: Decimal) -> tuple[list[int], Any]:
    normalized = expr.replace("×", "*").replace("÷", "/").replace("−", "-")
    normalized = re.sub(r"(?<![<>!=])=(?!=)", "==", normalized)
    try:
        tree = ast.parse(normalized, mode="eval")
    except SyntaxError:
        raise Unreadable(f"算术核验式语法不对：{expr}（示例：'E * H * K = L' 或 'c5 * c7 * c9 = c10'）") from None
    if not isinstance(tree.body, ast.Compare):
        raise Unreadable(f"算术核验式必须包含比较关系（=、!=、<、<=、>、>=）：{expr}")
    col_map: dict[str, int] = {}

    def validate(node: ast.AST) -> None:
        if isinstance(node, ast.Compare):
            if not all(isinstance(op, (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)) for op in node.ops):
                raise Unreadable(f"不支持的比较符：{expr}")
            validate(node.left)
            for comp in node.comparators:
                validate(comp)
        elif isinstance(node, ast.BinOp):
            if not isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
                raise Unreadable(f"只支持 + - * / 四则运算：{expr}")
            validate(node.left)
            validate(node.right)
        elif isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, (ast.UAdd, ast.USub)):
                raise Unreadable(f"不支持的一元运算：{expr}")
            validate(node.operand)
        elif isinstance(node, ast.Name):
            col_map[node.id] = _parse_col_id(node.id, spreadsheet=spreadsheet, max_col=max_col)
        elif isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return
        else:
            raise Unreadable(f"算术式只支持列代号、数字常数及 + - * / 与比较关系：{expr}")

    validate(tree.body)
    if not col_map:
        raise Unreadable(f"算术核验式未引用任何列：{expr}")
    ordered_cols = list(dict.fromkeys(col_map.values()))

    def eval_num(node: ast.AST, env: dict[int, Decimal]) -> Decimal:
        if isinstance(node, ast.Constant):
            return Decimal(str(node.value))
        if isinstance(node, ast.Name):
            return env[col_map[node.id]]
        if isinstance(node, ast.UnaryOp):
            val = eval_num(node.operand, env)
            return val if isinstance(node.op, ast.UAdd) else -val
        assert isinstance(node, ast.BinOp)
        left, right = eval_num(node.left, env), eval_num(node.right, env)
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        return left / right

    def compare_pair(op: ast.cmpop, left: Decimal, right: Decimal) -> bool:
        if isinstance(op, ast.Eq):
            return abs(left - right) <= tol
        if isinstance(op, ast.NotEq):
            return abs(left - right) > tol
        if isinstance(op, ast.Lt):
            return left < right
        if isinstance(op, ast.LtE):
            return left <= right + tol
        if isinstance(op, ast.Gt):
            return left > right
        return left >= right - tol

    def evaluate(row_cells: dict[int, _ScanCell]) -> tuple[str, str]:
        env: dict[int, Decimal] = {}
        non_num: list[str] = []
        for col in ordered_cols:
            cell = row_cells[col]
            if cell.state != "value":
                non_num.append(f"{cell.label}={cell.detail or '（空）'}")
            else:
                num = _to_decimal(cell.text)
                if num is None:
                    non_num.append(f"{cell.label}={_flat(cell.text, 40)!r}")
                else:
                    env[col] = num
        if non_num:
            return "non_numeric", "，".join(non_num)
        body = tree.body
        assert isinstance(body, ast.Compare)
        try:
            values = [eval_num(body.left, env), *(eval_num(comp, env) for comp in body.comparators)]
        except (ZeroDivisionError, InvalidOperation):
            raw = "，".join(f"{row_cells[c].label}={row_cells[c].text}" for c in ordered_cols)
            return "mismatch", f"{raw}（除零或算术无效）"
        ok = all(compare_pair(op, a, b) for op, a, b in zip(body.ops, values, values[1:]))
        if ok:
            return "ok", ""
        raw = "，".join(f"{row_cells[c].label}={row_cells[c].text}" for c in ordered_cols)
        computed = " vs ".join(_fmt_decimal(v) for v in values)
        return "mismatch", f"{raw}（算得 {computed}）"

    return ordered_cols, evaluate


def scan(task: Task, args: argparse.Namespace) -> None:
    """Project selected columns, enumerate empty/non-empty/distinct values, and verify arithmetic relations."""
    original = task.original(args.file)
    spreadsheet = original.suffix in SPREADSHEETS
    try:
        tol = Decimal(str(args.tol))
        if tol < 0:
            raise InvalidOperation
    except InvalidOperation:
        raise Unreadable(f"--tol 必须是非负数字：{args.tol}") from None

    sheet_obj: Sheet | None = None
    pdf_table_idx = 0
    word_table_idx = 0
    default_r1, default_r2 = 1, 0
    default_cols: list[int] = []
    if spreadsheet:
        if args.page or args.table:
            raise Unreadable("表格文件请用 --sheet（及可选 --range / --rows），不要用 --page 或 --table")
        if args.sheet:
            sheet_obj = original.sheet(args.sheet)
        elif len(original.sheets) == 1:
            sheet_obj = original.sheets[0]
        else:
            raise Unreadable(f"请用 --sheet 指定工作表：{'、'.join(s.name for s in original.sheets)}")
        try:
            drawn = [item for item in original.drawings[0] if item.get("sheet") == sheet_obj.name and item.get("cell")]
        except Unreadable:
            drawn = []
        drawn += [{**c, "control": True} for c in original.controls if c.get("sheet") == sheet_obj.name and c.get("cell")]
        drawn_boxes = [(item, parse_range(item.get("range") or item["cell"])) for item in drawn]
        total_rows = max(sheet_obj.rows, max((box[2] for _, box in drawn_boxes), default=0))
        max_col = max(sheet_obj.columns, max((box[3] for _, box in drawn_boxes), default=0))
        if not total_rows or not max_col:
            task.saw(args.file, kind="empty_sheet", sheet=sheet_obj.name)
            print(f"工作表「{sheet_obj.name}」为空。")
            return
        if args.range:
            rr1, rc1, rr2, rc2 = parse_range(args.range)
            default_r1, default_r2 = rr1, min(rr2, total_rows)
            default_cols = list(range(rc1, min(rc2, max_col) + 1))
        else:
            default_r2 = total_rows
        r1, r2 = _parse_row_span(args.rows, total_rows, default_r1, default_r2)
        header = f"{original.path.name}「{sheet_obj.name}」第 {r1}–{r2} 行（本表共 {total_rows} 行 × {max_col} 列）"
    elif original.suffix == ".pdf":
        if not args.page:
            raise Unreadable("PDF 文件用 look scan 请指定 --page 页码（及可选 --table 表序号，默认 1）")
        tables = original.page_tables(args.page)
        if not tables:
            raise Unreadable(f"{original.path.name} 第 {args.page} 页没有识别出表格；请用 look page 或 look render 查看")
        pdf_table_idx = args.table or 1
        if not 1 <= pdf_table_idx <= len(tables):
            raise Unreadable(f"第 {args.page} 页没有表 {pdf_table_idx}（共 {len(tables)} 张表）")
        pdf_table = tables[pdf_table_idx - 1]
        pdf_rows = pdf_table["rows"]
        total_rows = len(pdf_rows)
        max_col = max((len(row) for row in pdf_rows), default=0)
        r1, r2 = _parse_row_span(args.rows, total_rows)
        pdf_spans = original.spanning_cells(args.page, pdf_table)
        pdf_pics: dict[tuple[int, int], list[str]] = {}
        for item in original.page_pictures(args.page):
            if item["cell"] and item["cell"][0] == pdf_table_idx:
                pdf_pics.setdefault((item["cell"][1], item["cell"][2]), []).append(_pictured(original, item))
        header = f"{original.path.name} page:{args.page} 表 {pdf_table_idx} 第 {r1}–{r2} 行（共 {total_rows} 行 × {max_col} 列）"
    elif original.suffix in WORD:
        if not original.tables:
            raise Unreadable(f"{original.path.name} 没有表格")
        if not args.table and len(original.tables) > 1:
            raise Unreadable(f"请用 --table 指定表序号（共 {len(original.tables)} 张表）")
        word_table_idx = args.table or 1
        if not 1 <= word_table_idx <= len(original.tables):
            raise Unreadable(f"{original.path.name} 没有表 {word_table_idx}（共 {len(original.tables)} 张表）")
        word_rows = original.tables[word_table_idx - 1]
        total_rows = len(word_rows)
        max_col = max((len(row) for row in word_rows), default=0)
        r1, r2 = _parse_row_span(args.rows, total_rows)
        header = f"{original.path.name} 表 {word_table_idx} 第 {r1}–{r2} 行（共 {total_rows} 行 × {max_col} 列）"
    else:
        raise Unreadable(f"{original.path.name} 不支持表格扫描；图片文件请用 look render 查看")

    proj_cols = _parse_col_list(args.columns, spreadsheet=spreadsheet, max_col=max_col)
    empty_cols = _parse_col_list(args.empty, spreadsheet=spreadsheet, max_col=max_col)
    non_empty_cols = _parse_col_list(args.non_empty, spreadsheet=spreadsheet, max_col=max_col)
    distinct_cols = _parse_col_list(args.distinct, spreadsheet=spreadsheet, max_col=max_col)
    where_cols, predicates = _compile_where(args.where, spreadsheet=spreadsheet, max_col=max_col)
    compiled_checks = [(expr, *_compile_formula(expr, spreadsheet=spreadsheet, max_col=max_col, tol=tol)) for expr in (args.check or [])]
    check_cols = [c for _, cols, _ in compiled_checks for c in cols]

    needed_cols = list(dict.fromkeys([*proj_cols, *empty_cols, *non_empty_cols, *distinct_cols, *where_cols, *check_cols]))
    if not needed_cols:
        needed_cols = default_cols or list(range(1, max_col + 1))
    if not proj_cols:
        proj_cols = list(needed_cols)

    def read_cell(row: int, col: int) -> _ScanCell:
        if spreadsheet:
            assert sheet_obj is not None
            coord = f"{sheet_obj.name}!{cell_name(row, col)}"
            anchor = sheet_obj.anchor(row, col)
            graphics = [_control(item) if item.get("control") else f"〔图 {item['name']}〕" for item, (ir1, ic1, ir2, ic2) in drawn_boxes if ir1 <= row <= ir2 and ic1 <= col <= ic2]
            origin = f"〔合并自 {cell_name(*anchor)}〕" if anchor != (row, col) else ""
            if anchor in sheet_obj.values:
                return _ScanCell(coord, coord, shown(sheet_obj.values[anchor]), "value", origin + "".join(graphics))
            if anchor in sheet_obj.formulas:
                return _ScanCell(coord, coord, "", "unknown", f"{origin}〔公式无缓存值：{_flat(sheet_obj.formulas[anchor], 40)}〕")
            if anchor in sheet_obj.rich_cells:
                return _ScanCell(coord, coord, "", "unknown", f"{origin}〔单元格含内嵌内容，值未知〕")
            if graphics:
                return _ScanCell(coord, coord, "", "graphic", origin + "".join(graphics))
            return _ScanCell(coord, coord, "", "empty")
        if original.suffix == ".pdf":
            label = f"page:{args.page} 表{pdf_table_idx} 行{row} 列{col}"
            val = pdf_rows[row - 1][col - 1] if col <= len(pdf_rows[row - 1]) else ""
            pics = pdf_pics.get((row, col), [])
            span_hint = pdf_spans.get(row, {}).get(col, "")
            if val:
                return _ScanCell(f"page:{args.page}", label, val, "value", "".join(pics))
            if span_hint:
                return _ScanCell(f"page:{args.page}", label, "", "unknown", span_hint)
            if pics:
                return _ScanCell(f"page:{args.page}", label, "", "graphic", "".join(pics))
            return _ScanCell(f"page:{args.page}", label, "", "empty")
        coord = f"table:{word_table_idx}:{row}:{col}"
        val = word_rows[row - 1][col - 1].strip() if col <= len(word_rows[row - 1]) else ""
        return _ScanCell(coord, coord, val, "value" if val else "empty")

    matched_rows: list[tuple[int, dict[int, _ScanCell]]] = []
    for row in range(r1, r2 + 1):
        row_cells = {col: read_cell(row, col) for col in needed_cols}
        if all(pred(row_cells) for pred in predicates):
            matched_rows.append((row, row_cells))

    out_lines: list[str] = [
        f"{header}；扫描列：{','.join(_col_label(c, spreadsheet=spreadsheet) for c in needed_cols)}；"
        + (f"符合筛选 {len(matched_rows)}/{r2 - r1 + 1} 行" if predicates else f"共扫描 {len(matched_rows)} 行")
    ]
    truncated = False

    def emit_capped(items: list[str], cap: int) -> list[str]:
        nonlocal truncated
        if len(items) > cap:
            truncated = True
            return [*items[:cap], f"  …其余 {len(items) - cap} 项未列出（缩小 --rows 范围继续核对）"]
        return items

    for col in empty_cols:
        cname = _col_label(col, spreadsheet=spreadsheet)
        empties = [rc[col].label for _, rc in matched_rows if rc[col].state == "empty"]
        unknowns = [f"{rc[col].label}={rc[col].detail}" for _, rc in matched_rows if rc[col].state == "unknown"]
        graphics = [f"{rc[col].label}={rc[col].detail}" for _, rc in matched_rows if rc[col].state == "graphic"]
        filled = len(matched_rows) - len(empties) - len(unknowns)
        out_lines.append(f"判空 {cname}：空 {len(empties)} 行，非空 {filled} 行（其中仅图/控件 {len(graphics)} 行），未知 {len(unknowns)} 行")
        if empties:
            out_lines.extend(emit_capped([f"  空：{item}" for item in empties], 80))
        if unknowns:
            out_lines.extend(emit_capped([f"  未知（不能当空白）：{item}" for item in unknowns], 40))

    for col in non_empty_cols:
        cname = _col_label(col, spreadsheet=spreadsheet)
        present = [f"{rc[col].label}={_flat(rc[col].text, 80) if rc[col].state == 'value' else rc[col].detail}" for _, rc in matched_rows if rc[col].state in ("value", "graphic")]
        unknowns = [f"{rc[col].label}={rc[col].detail}" for _, rc in matched_rows if rc[col].state == "unknown"]
        out_lines.append(f"非空 {cname}：非空 {len(present)} 行，未知 {len(unknowns)} 行")
        out_lines.extend(emit_capped([f"  {item}" for item in present], 80))
        if unknowns:
            out_lines.extend(emit_capped([f"  未知：{item}" for item in unknowns], 30))

    for col in distinct_cols:
        cname = _col_label(col, spreadsheet=spreadsheet)
        counts: Counter[str] = Counter()
        samples: dict[str, list[str]] = {}
        empty_n = unknown_n = graphic_n = 0
        for _, rc in matched_rows:
            cell = rc[col]
            if cell.state == "value":
                key = _flat(cell.text, 120)
                counts[key] += 1
                bucket = samples.setdefault(key, [])
                if len(bucket) < 2:
                    bucket.append(cell.label)
                else:
                    bucket[1] = cell.label
            elif cell.state == "empty":
                empty_n += 1
            elif cell.state == "graphic":
                graphic_n += 1
            else:
                unknown_n += 1
        out_lines.append(f"去重 {cname}：不同值 {len(counts)} 种，空 {empty_n} 行，仅图/控件 {graphic_n} 行，未知 {unknown_n} 行")
        dist_items = [f"  {val!r} ×{cnt}（如 {' … '.join(samples[val])}）" for val, cnt in counts.most_common()]
        out_lines.extend(emit_capped(dist_items, 80))

    for expr, _cols, evaluator in compiled_checks:
        ok_n = 0
        mismatches: list[str] = []
        non_numerics: list[str] = []
        for _, rc in matched_rows:
            status_code, detail = evaluator(rc)
            if status_code == "ok":
                ok_n += 1
            elif status_code == "mismatch":
                mismatches.append(f"  不符：{detail}")
            else:
                non_numerics.append(f"  非纯数值/未知：{detail}")
        out_lines.append(f"算术核验 {expr}：相符 {ok_n} 行，不符 {len(mismatches)} 行，非纯数值/未知 {len(non_numerics)} 行")
        out_lines.extend(emit_capped(mismatches, 80))
        if non_numerics:
            out_lines.extend(emit_capped(non_numerics, 50))

    has_analysis = bool(empty_cols or non_empty_cols or distinct_cols or compiled_checks)
    if args.show_rows or not has_analysis:
        row_lines: list[str] = []
        for row, rc in matched_rows:
            parts = []
            for col in proj_cols:
                cell = rc[col]
                if cell.state == "value":
                    parts.append(f"{cell.label}={cell.detail}{_flat(cell.text, 120)}")
                elif cell.state in ("unknown", "graphic"):
                    parts.append(f"{cell.label}={cell.detail}")
            if parts:
                row_lines.append(" | ".join(parts))
            elif predicates:
                row_lines.append(f"（第 {row} 行在投影列为空）")
        out_lines.extend(emit_capped(row_lines, args.limit))

    used = 0
    printed = 0
    for line in out_lines:
        if printed and used + len(line) > BUDGET:
            truncated = True
            print(f"未显示：输出达到单次上限（其余 {len(out_lines) - printed} 行略去，请用 --rows 分段扫描）。")
            break
        print(line)
        used += len(line) + 1
        printed += 1
    else:
        if not truncated:
            print("所选行与列的扫描结果已全部显示。")

    if not predicates and not truncated:
        if spreadsheet and sheet_obj is not None:
            sorted_cols = sorted(needed_cols)
            start_c = prev_c = sorted_cols[0]
            for col in [*sorted_cols[1:], sorted_cols[-1] + 2]:
                if col != prev_c + 1:
                    task.saw(args.file, kind="cells", sheet=sheet_obj.name, area=[r1, start_c, r2, prev_c])
                    start_c = col
                prev_c = col
        elif original.suffix in WORD and set(needed_cols) == set(range(1, max_col + 1)):
            task.saw(args.file, kind="table", table=word_table_idx, start=r1, end=r2)


def uphold(task: Task, args: argparse.Namespace) -> None:
    problem = task.uphold(args.clause, args.reason)
    print(f"没有记下：{problem}" if problem else f"{args.clause}：维持原结论")
    status(task, args)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="look", description="查看原件、提交结论")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name: str, run: Any, summary: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=summary)
        sub.set_defaults(run=run)
        return sub

    command("outline", outline, "一份文件有什么：工作表、页、段落、图片").add_argument("file")
    sub = command("cells", cells, "读一张工作表的单元格")
    sub.add_argument("file")
    sub.add_argument("--sheet", nargs="+", help="工作表名；可写几张，* 表示每一张（每张一份表单的工作簿，一次读各表的同一块）")
    sub.add_argument("--range", nargs="+", help="如 A1:Q60，可写几块；不写则从头读")
    sub.add_argument("--rows", type=int, default=80, help="一次最多读多少行")
    sub = command("scan", scan, "按列投影、判空/去重或算术关系全表扫描（表格、PDF 表、Word 表）")
    sub.add_argument("file")
    sub.add_argument("--sheet", help="表格文件的工作表名")
    sub.add_argument("--range", help="表格文件的起止区域，如 A12:Q250")
    sub.add_argument("--page", type=int, help="PDF 页码")
    sub.add_argument("--table", type=int, help="PDF 或 Word 表序号（从 1 开始）")
    sub.add_argument("--rows", help="起止行号，如 12:250")
    sub.add_argument("--columns", nargs="+", help="只看这些列，如 E,H,K,L 或 2,5,7,8")
    sub.add_argument("--empty", nargs="+", help="列出这些列为空与未知（无缓存公式/跨行）的精确坐标")
    sub.add_argument("--non-empty", nargs="+", help="列出这些列非空的行与坐标")
    sub.add_argument("--distinct", nargs="+", help="统计这些列的不同取值、次数与代表坐标")
    sub.add_argument("--where", nargs="+", help="按列值筛选行，如 'E=关键' 'H!=N/A' 'c2~气密'")
    sub.add_argument("--check", nargs="+", help="逐行核验纯算术/大小关系，如 'E * H * K = L' 或 'c5 * c7 * c9 = c10'")
    sub.add_argument("--tol", type=float, default=0.0, help="算术比较允许的绝对误差（默认 0）")
    sub.add_argument("--show-rows", action="store_true", help="在做判空/去重/算术核验时同时列出投影行")
    sub.add_argument("--limit", type=int, default=120, help="最多列出多少条投影行")
    sub = command("find", find, "在一份文件（或 * 表示本批全部文件）里查找文字，可一次查多个词")
    sub.add_argument("file")
    sub.add_argument("text", nargs="+")
    sub.add_argument("--sheet", help="只查这一张工作表（这样查过的不能当作整份文件查过）")
    sub = command("page", page, "读 PDF 的一页：有表格按行列读，没有表格读文字层")
    sub.add_argument("file")
    sub.add_argument("page", type=int)
    sub.add_argument("--table", type=int, help="只读这一张表")
    sub.add_argument("--start", type=int, default=1, help="配合 --table：从第几行读起")
    sub.add_argument("--raw", action="store_true", help="读文字层的原顺序")
    sub.add_argument("--offset", type=int, default=0)
    sub = command("paragraphs", paragraphs, "读 Word 的段落")
    sub.add_argument("file")
    sub.add_argument("--start", type=int, default=1)
    sub = command("table", table, "读 Word 的一张表")
    sub.add_argument("file")
    sub.add_argument("table", type=int)
    sub.add_argument("--start", type=int, default=1)
    command("pictures", pictures, "列出内嵌图片和绘制的图形").add_argument("file")
    sub = command("picture", picture, "取出内嵌图片，可一次取几张")
    sub.add_argument("file")
    sub.add_argument("name", nargs="+", help="look pictures 列出的名称；只写文件名（image2.png）也行")
    for name, run, summary in (("render", render, "把一页渲染成图片来看"), ("ocr", ocr, "让视觉模型转写一页或一张图")):
        sub = command(name, run, summary)
        sub.add_argument("file")
        sub.add_argument("--page", type=int, default=1)
        sub.add_argument("--dpi", type=int)
        sub.add_argument("--clip", help="放大局部：页面网格如 C3:E5（不是单元格），或 左,上,右,下 的比例")
        if name == "render":
            sub.add_argument("--grid", action="store_true", help="画出 A–J × 1–10 的格子，便于指位置")
            sub.add_argument("--sheet", help="表格文件：只看这张工作表排版出的页")
            sub.add_argument("--range", help="表格文件：只看这块单元格区域（如 A1:S10），排在一页上")
        if name == "ocr":
            sub.add_argument("--picture", help="转写一张内嵌图片，而不是一页")
            sub.add_argument("--ask", help="换一个转写要求")
    sub = command("note", note, "把一条有出处的事实记入案卷")
    sub.add_argument("--topic", required=True, help="这条事实是关于什么的，如 客户零件号、版本、表头位置")
    sub.add_argument("--fact", required=True)
    sub.add_argument("--file", required=True)
    sub.add_argument("--where", required=True)
    sub.add_argument("--quote", required=True)
    sub.add_argument("--section", help="所在区域角色，如 表头区、图框区、表体明细、表尾签署区")
    sub.add_argument("--seen", action="store_true", help="所见类：图章、签名、扫描页上的内容")
    sub = command("notes", notes, "读案卷：同批审核员记下的、带出处的事实")
    sub.add_argument("file", nargs="?")
    sub.add_argument("--topic")
    command("clause", clause, "查这份文件的另一条条款的原文；不写编号则列出全部条款").add_argument("id", nargs="*")
    sub = command("uphold", uphold, "质证后维持一条结论")
    sub.add_argument("clause")
    sub.add_argument("reason")
    command("submit", submit, "提交结论：JSON 文件的路径，或 - 表示从标准输入读").add_argument("path")
    command("status", status, "哪些条款还没有结论")

    warnings.filterwarnings("ignore")
    args = parser.parse_args(argv)
    started = time.time()
    outcome = "ok"
    try:
        task = Task()
        if os.environ.get("AUDIT_CLOSING") and args.command not in CLOSING:
            # The time for reading is over: what is left is to put on record what was read.
            raise Unreadable("时间到了，不能再读。现在用已经读到的提交结论（look submit）；没查清的要点写 unknown，说明还差什么。")
        args.run(task, args)
        _clock(task)
    except Unreadable as error:
        outcome = "unreadable"
        print(f"读不了：{error}")
    except BrokenPipeError:
        # The auditor piped the reading into something that stopped reading (head): not a failure of the reading.
        outcome = "cut"
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    finally:
        # What was looked at, in order: the record of how far the reading went.
        try:
            state = Path(os.environ.get("AUDIT_WORK") or ".") / STATE
            state.mkdir(exist_ok=True)
            entry = {key: value for key, value in vars(args).items() if key != "run" and value is not None}
            with (state / "looks.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({**entry, "phase": os.environ.get("AUDIT_PHASE", "audit"), "outcome": outcome, "seconds": round(time.time() - started, 2)}, ensure_ascii=False) + "\n")
        except OSError:
            pass
    return 0 if outcome == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
