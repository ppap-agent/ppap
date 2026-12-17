"""Process register layout, roles and original observations."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, List, Optional, Tuple

from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_lib.nio.cross_file_extractors import (
    normalize_key,
)
from audit.engine.checkers.control_plan_section_headers import has_business_text
from audit.evidence import read_cell
from audit.kinds import PpapDocumentType
from audit.models import EvidenceSource, ExcelCell, ExcelRange
from audit.proofs import ReadScope
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
)
from audit.tools.compare import inline_field_value
from audit.tools.read import ref
from audit.tools.scan_transcription import UNREADABLE
from audit.tools.visual import OpticalReads

PLAN = PpapDocumentType.CONTROL_PLAN

SCL = PpapDocumentType.PROCESS_SPECIAL_CHARACTERISTIC_LIST

FLOW_NAMES = ("过程流程图", "pfc", "pfd", "process flow")

SCL_NAMES = ("特殊特性清单", "特性清单")


def merge_at(sheet: Worksheet, row: int, col: int):
    return next((area for area in sheet.merged_cells.ranges if area.min_row <= row <= area.max_row and area.min_col <= col <= area.max_col), None)


def merged_cell(carrier: CarrierWorkbook, sheet: Worksheet, row: int, col: int) -> Cell:
    area = merge_at(sheet, row, col)
    return cell(carrier, sheet, area.min_row, area.min_col) if area else cell(carrier, sheet, row, col)


PFMEA_CHANGE_SHEETS = ("变更履历", "更新履历", "变更记录", "changelog", "revision")


def pfmea_header_value(carrier: CarrierWorkbook, sheet: Worksheet, aliases: tuple[str, ...]) -> Cell | None:
    found = find_label(sheet, aliases)
    if found is None:
        return None
    row, col = found
    heading = cell(carrier, sheet, row, col)
    if heading.unread:
        return heading
    for separator in ("：", ":"):
        _, split, suffix = heading.text.replace("\n", "").replace("\r", "").partition(separator)
        if split and suffix.strip() and suffix.strip().casefold() not in BLANKS:
            return replace(heading, raw=suffix.strip())
    area = merge_at(sheet, row, col)
    first = (area.max_col if area is not None else col) + 1
    last = min(first + 3, sheet.max_column)
    for index in range(first, last + 1):
        value = cell(carrier, sheet, row, index)
        if value.unread or value.present():
            return value
    return cell(carrier, sheet, row, first)


SCL_FIELDS = {
    "char_class": ["特性分类"],
    "char_description": ["特性描述"],
    "char_value": ["特性值"],
    "special_type": ["特殊特性种类", "特殊特性类别"],
    "control_method": ["控制方法", "制造过程", "控制方法（制造过程）"],
    "sample_size": ["样本数", "样本量", "样本容量"],
    "frequency": ["频次", "频率"],
}

FLOW_FIELDS = {
    "operation_no": ["工序号", "工序编号", "operation no", "process no"],
    "operation_name": [
        "工序名称",
        "工序内容",
        "过程名称",
        "operation name",
        "process name",
    ],
}

CP_PFMEA_FIELDS = {
    "process_step": ["过程步骤", "过程项目", "Process Step", "Process Item"],
    **FLOW_FIELDS,
    "special_char": ["特殊特性", "Special Characteristic", "特性"],
    "characteristic": ["过程特性", "产品特性", "特性", "characteristic"],
    "prevention_control": [
        "现行预防控制",
        "预防控制",
        "控制预防",
        "预防措施",
        "Prevention Control",
        "prevention",
        "preventive",
    ],
    "detection_control": [
        "现行探测控制",
        "探测控制",
        "控制探测",
        "探测措施",
        "Detection Control",
        "detection",
        "detective",
    ],
}

STAGE_ALIASES = (
    ("prototype", ("样件", "prototype", "ots", "pp")),
    ("pre_launch", ("试生产", "pre-launch")),
    ("production", ("批量生产", "mass production", "量产", "生产", "production", "sop")),
)

PFMEA_MEASURE_FIELDS = {
    **CP_PFMEA_FIELDS,
    "current_prevention_control": [
        "现行预防控制",
        "Current Prevention Control",
        "Current Prevention",
        "现行预防",
    ],
    "current_detection_control": [
        "现行探测控制",
        "Current Detection Control",
        "Current Detection",
        "现行探测",
    ],
    "legacy_prevention_control": [
        "预防控制",
        "预防措施",
        "控制预防",
        "Prevention Control",
        "Preventive Action",
    ],
    "legacy_detection_control": [
        "探测措施",
        "探测控制",
        "控制探测",
        "Detection Control",
        "Detection Action",
        "Detective Action",
    ],
}

PFD_CHARACTERISTIC_FIELDS = {
    "product_char_name": ["产品特殊特性"],
    "product_char_type": ["产品特性类别", "产品特性"],
    "process_char_name": ["过程特殊特性", "过程特性"],
    "process_char_type": ["过程特性类别", "过程特性"],
}

PFD_SCL_FIELDS = {
    "char_class": ["特性分类"],
    "char_description": ["特性描述"],
    "char_value": ["特性值"],
    "special_type": ["特殊特性种类", "特殊特性类别"],
}


def header_fact(value: Cell, role: str, aliases: Mapping[str, tuple[str, ...]], scope: ReadScope) -> RawFact[Any]:
    if value.unread:
        return Unread(f"未读清{role}", value.source)
    # A neighbouring label cannot supply the preceding field.
    if any(normalize_key(value.text) == normalize_key(label) for key, names in aliases.items() if key != role for label in names):
        return MissingSlot(scope)
    for line in value.source.excerpt.splitlines():
        label = re.split("[:：]", line, maxsplit=1)[0].strip()
        if normalize_key(label) in {normalize_key(name) for name in aliases[role]} and label != line.strip():
            suffix = inline_field_value(value.source.excerpt, label)
            if suffix is None:
                return Unread(f"{role}有多个不一致的填写内容", value.source)
            return Read(suffix, value.source, inline_label=label)
    return Read(value.raw, value.source)


def positioned_value(carrier: CarrierWorkbook, sheet: Worksheet, row: int, col: int, *, revision: bool = False) -> Cell:
    area = merge_at(sheet, row, col)
    if revision and area and area.min_row == area.max_row:
        below = merge_at(sheet, row + 1, col)
        if below and below.min_row == row + 1 and (below.min_col, below.max_col) == (area.min_col, area.max_col):
            return cell(carrier, sheet, below.min_row, below.min_col)
    return merged_cell(carrier, sheet, row, (area.max_col if area else col) + 1)


def flow_process_names(carrier: CarrierWorkbook, sheet: Worksheet, field: str = "工序名称") -> tuple[Cell, ...]:
    """Read process labels below every exact header, including horizontally merged entries."""
    physical = tuple(item for row in sheet.iter_rows() for item in row if item.value is not None)
    columns: dict[int, int] = {}
    for item in physical:
        if normalize_key(item.value) == field and item.data_type != "e":
            columns.setdefault(int(item.column), int(item.row))
    found: list[Cell] = []
    for row in range(1, sheet.max_row + 1):
        for col, header in columns.items():
            if row <= header:
                continue
            item = merged_cell(carrier, sheet, row, col)
            if (item.present() and normalize_key(item.text) != field) or item.unread:
                found.append(item)
    return tuple({item.source: item for item in found}.values())


def result_cell(fact: Any) -> Cell | None:
    from audit.tools.audit_ir import Read, Unread

    if isinstance(fact, Read):
        return Cell(fact.raw, fact.source)
    if isinstance(fact, Unread) and fact.source is not None:
        return Cell(None, fact.source, unread=True)
    return None


def flow_legend_cell(carrier: CarrierWorkbook, fact: Any, row: int) -> Cell | None:
    value = result_cell(fact)
    if value is None or not value.unread or not isinstance(site := value.source.locator, ExcelCell) or carrier.source_format not in {"xlsx", "xlsm"}:
        return value
    table = next((table for table in carrier.doc.snapshot["tables"] if table["id"] == site.sheet), None)
    source_row, column = coordinate_to_tuple(site.cell)
    if table is None or source_row != row or row > table["rows"] or column > table["cols"]:
        return value
    cell = read_cell(table, row, column)
    if cell["state"] != "unknown_visual_evidence" or cell["merge"]:
        return value
    for index in cell["source"]["visual_evidence"]:
        interior = table["visual_evidence"][index].get("connector_interior_rows")
        if interior is None or not interior[0] <= row <= interior[1]:
            return value
    # The cell has no scalar, and every overlapping foreground object connects other rows.
    return Cell(None, value.source.model_copy(update={"kind": "visual", "excerpt": "覆盖本格的绘图范围均来自连接其他行的无字线条"}))


def split_lines(value: str) -> list[str]:
    return [line.strip() for line in value.splitlines() if line.strip()]


CP_HEADER_ROWS = 20

CP_HEADER_COLS = 30

CP_SPECIAL_ALIASES = ("特殊特性分类", "特殊特性", "特性分类")

CP_SELECTED_MARKS = frozenset("■☑✓√✔☒▄")

CP_UNSELECTED_MARKS = frozenset("□☐▢")


def cp_wide_section(
    ws: Any,
    row: int,
    *,
    table_left: int,
    table_right: int,
    required_col: int | None = None,
) -> bool:
    table_width = max(1, table_right - table_left + 1)
    min_width = max(4, (table_width * 3 + 3) // 4)
    for merged_range in getattr(getattr(ws, "merged_cells", None), "ranges", []):
        if not (merged_range.min_row <= row <= merged_range.max_row):
            continue
        merged_width = merged_range.max_col - merged_range.min_col + 1
        if merged_width < min_width:
            continue
        if merged_range.min_col > table_left + 1:
            continue
        if required_col is not None and not (merged_range.min_col <= required_col <= merged_range.max_col):
            continue
        if required_col is None and merged_range.max_col < table_right - 1:
            continue
        if not has_business_text(ws.cell(merged_range.min_row, merged_range.min_col).value):
            continue

        has_trailing_detail_text = False
        for col in range(merged_range.max_col + 1, table_right + 1):
            if has_business_text(ws.cell(row, col).value):
                has_trailing_detail_text = True
                break
        if has_trailing_detail_text:
            continue
        return True
    return False


PFMEA_HEADER_PATTERNS = (
    "processitem",
    "processstep",
    "processname",
    "systemsubsystem",
    "partelementof",
    "nameofprocess",
    "functionoftheprocess",
    "functionofprocessstep",
    "系统子系统零件要素或过程名称",
    "过程步骤的功能",
    "过程项目的功能",
    "过程功能要求",
)


def cp_special_column(ws: Any) -> Tuple[Optional[int], Optional[int]]:
    """更精确地查找特殊特性分类列，避免误匹配。

    支持单行 / 多行拆分表头（如 Cetus "特殊" + "特性" + "分类" 跨行）、
    中英文混排（如 Sirius "Special Char. Class\\n特殊特性分类"）等场景。
    """
    scan_rows = min(CP_HEADER_ROWS, ws.max_row)
    scan_cols = min(CP_HEADER_COLS, ws.max_column)

    # ---------- Strategy 1: 单 cell 中文匹配 ----------
    for row in range(1, scan_rows + 1):
        for col in range(1, scan_cols + 1):
            val = ws.cell(row=row, column=col).value
            if not isinstance(val, str):
                continue
            val_clean = val.replace("\n", "").replace("\r", "").replace(" ", "").strip()
            for kw in CP_SPECIAL_ALIASES:
                if kw in val_clean:
                    return row, col

    # ---------- Strategy 2: 单 cell 英文组合匹配 ----------
    for row in range(1, scan_rows + 1):
        for col in range(1, scan_cols + 1):
            val = ws.cell(row=row, column=col).value
            if not isinstance(val, str):
                continue
            val_lower = re.sub(r"\s+", " ", val.strip()).lower()
            if "special" in val_lower and ("char" in val_lower or "character" in val_lower or "characteristic" in val_lower) and "class" in val_lower:
                return row, col

    # ---------- Strategy 3: 纵向拼接同列相邻 cell 匹配 ----------
    for col in range(1, scan_cols + 1):
        concat = ""
        last_row = 0
        for row in range(1, scan_rows + 1):
            val = ws.cell(row=row, column=col).value
            if isinstance(val, str) and val.strip():
                concat += val.replace("\n", "").replace("\r", "").replace(" ", "")
                last_row = row
        for kw in CP_SPECIAL_ALIASES:
            if kw in concat:
                return last_row, col

    return None, None


def cp_column(
    ws: Any,
    cn_keywords: list[str],
    en_keywords: list[str] | None = None,
    *,
    exclude_cols: set[int] | None = None,
    use_vertical_concat: bool = True,
) -> Tuple[Optional[int], Optional[int]]:
    """在表头区域查找包含任一关键词的列。

    Parameters
    ----------
    cn_keywords : list[str]
        中文关键词，按优先级排列。
    en_keywords : list[str] | None
        英文关键词（可选）。
    exclude_cols : set[int] | None
        排除的列号集合（避免和已匹配列重复）。
    use_vertical_concat : bool
        是否启用纵向拼接策略。

    Returns
    -------
    (row, col) 或 (None, None)
    """
    scan_rows = min(CP_HEADER_ROWS, ws.max_row)
    scan_cols = min(CP_HEADER_COLS, ws.max_column)
    exclude = exclude_cols or set()

    # Pass 0: 精确匹配（cell 文本去空白后 == 关键词）
    all_kws_p0 = cn_keywords + (en_keywords or [])
    for row in range(1, scan_rows + 1):
        for col in range(1, scan_cols + 1):
            if col in exclude:
                continue
            val = ws.cell(row=row, column=col).value
            if not isinstance(val, str):
                continue
            val_clean = val.replace("\n", "").replace("\r", "").replace(" ", "").strip()
            for kw in all_kws_p0:
                if val_clean == kw or val_clean.lower() == kw.lower():
                    return row, col

    # Pass 1: 逐 cell 中文子串匹配
    for row in range(1, scan_rows + 1):
        for col in range(1, scan_cols + 1):
            if col in exclude:
                continue
            val = ws.cell(row=row, column=col).value
            if not isinstance(val, str):
                continue
            val_clean = val.replace("\n", "").replace("\r", "").replace(" ", "").strip()
            for kw in cn_keywords:
                if kw in val_clean:
                    return row, col

    # Pass 2: 逐 cell 英文子串匹配
    if en_keywords:
        for row in range(1, scan_rows + 1):
            for col in range(1, scan_cols + 1):
                if col in exclude:
                    continue
                val = ws.cell(row=row, column=col).value
                if not isinstance(val, str):
                    continue
                val_lower = val.replace("\n", "").replace("\r", "").replace(" ", "").strip().lower()
                for kw in en_keywords:
                    if kw.lower() in val_lower:
                        return row, col

    # Pass 3: 纵向拼接
    if use_vertical_concat:
        for col in range(1, scan_cols + 1):
            if col in exclude:
                continue
            concat = ""
            last_row = 0
            for row in range(1, scan_rows + 1):
                val = ws.cell(row=row, column=col).value
                if isinstance(val, str) and val.strip():
                    concat += val.replace("\n", "").replace("\r", "").replace(" ", "")
                    last_row = row
            all_kws = cn_keywords + (en_keywords or [])
            for kw in all_kws:
                if kw.lower() in concat.lower():
                    return last_row, col

    return None, None


def cp_column_near(
    ws: Any,
    *,
    anchor_row: int,
    anchor_col: int,
    cn_keywords: list[str],
    en_keywords: list[str] | None = None,
    exclude_cols: set[int] | None = None,
    row_before: int = 1,
    row_after: int = 4,
    col_before: int = 1,
    col_after: int = 8,
) -> Tuple[Optional[int], Optional[int]]:
    """在锚点附近搜索列，避免误命中前置元数据区表头。"""
    exclude = exclude_cols or set()
    row_start = max(1, anchor_row - row_before)
    row_end = min(ws.max_row, anchor_row + row_after)
    col_start = max(1, anchor_col - col_before)
    col_end = min(ws.max_column, anchor_col + col_after)

    def _clean(v: Any) -> str:
        if not isinstance(v, str):
            return ""
        return v.replace("\n", "").replace("\r", "").replace(" ", "").strip()

    all_kws = cn_keywords + (en_keywords or [])

    # Pass 0: 精确匹配
    for row in range(row_start, row_end + 1):
        for col in range(col_start, col_end + 1):
            if col in exclude:
                continue
            val_clean = _clean(ws.cell(row=row, column=col).value)
            if not val_clean:
                continue
            for kw in all_kws:
                if val_clean == kw or val_clean.lower() == kw.lower():
                    return row, col

    # Pass 1: 子串匹配
    for row in range(row_start, row_end + 1):
        for col in range(col_start, col_end + 1):
            if col in exclude:
                continue
            val_clean = _clean(ws.cell(row=row, column=col).value)
            if not val_clean:
                continue
            for kw in cn_keywords:
                if kw in val_clean:
                    return row, col
            if en_keywords:
                val_lower = val_clean.lower()
                for kw in en_keywords:
                    if kw.lower() in val_lower:
                        return row, col
    return None, None


def stage_text(value: Any) -> str:
    return str(value).replace("\n", "").replace("\r", "").replace(" ", "").lower().strip()


def stage_alias_patterns() -> List[Tuple[str, str]]:
    patterns: List[Tuple[str, str]] = []
    for stage, aliases in STAGE_ALIASES:
        for alias in aliases:
            patterns.append((stage, alias.replace(" ", "").lower()))
    patterns.sort(key=lambda item: len(item[1]), reverse=True)
    return patterns


def stage_alias_boundary(text: str, start: int, end: int) -> bool:
    """A Latin stage word is a word of its own: "pp" inside "supplier" or "appr." names no stage, nor does the page count "pp."."""
    alias = text[start:end]
    # Spaces are already removed, so only a short abbreviation ("pp", "ots", "sop") is checked for neighbouring letters.
    if not alias.isascii() or not alias.isalpha() or len(alias) > 3:
        return True
    before = text[start - 1] if start > 0 else ""
    after = text[end] if end < len(text) else ""
    if (before.isascii() and before.isalpha()) or (after.isascii() and after.isalpha()):
        return False
    return not (alias == "pp" and after == ".")


def stage_occurrences(text: str) -> List[Tuple[int, int, str]]:
    normalized = stage_text(text)
    if not normalized:
        return []

    spans: List[Tuple[int, int, str]] = []
    for stage, alias in stage_alias_patterns():
        start = normalized.find(alias)
        while start != -1:
            end = start + len(alias)
            overlaps = any(not (end <= span_start or start >= span_end) for span_start, span_end, _ in spans)
            if not overlaps and stage_alias_boundary(normalized, start, end):
                spans.append((start, end, stage))
            start = normalized.find(alias, start + 1)

    spans.sort(key=lambda item: (item[0], item[1]))
    return spans


def classify_stage(text: str) -> Optional[str]:
    if not text:
        return None

    stages: List[str] = []
    for _, _, stage in stage_occurrences(text):
        if stage not in stages:
            stages.append(stage)

    if not stages:
        return None
    if "production" in stages:
        return "production"
    if "pre_launch" in stages:
        return "pre_launch"
    return stages[0]


def selected_in_stage_cell(text: str) -> List[str]:
    normalized = stage_text(text)
    if not normalized:
        return []

    mark_positions = [idx for idx, char in enumerate(normalized) if char in CP_SELECTED_MARKS]
    if not mark_positions:
        return []

    stages = stage_occurrences(normalized)
    if not stages:
        return []

    # A complete checkbox list fixes the label/mark order. Looking only
    # at selected marks binds a prefix checkbox to the preceding label.
    boxes = [(index, char in CP_SELECTED_MARKS) for index, char in enumerate(normalized) if char in CP_SELECTED_MARKS or char in CP_UNSELECTED_MARKS]
    if len(boxes) == len(stages):
        prefix = all((stages[index - 1][1] if index else 0) <= position < start for index, ((position, _), (start, _, _)) in enumerate(zip(boxes, stages)))
        suffix = all(end <= position < (stages[index + 1][0] if index + 1 < len(stages) else len(normalized)) for index, ((position, _), (_, end, _)) in enumerate(zip(boxes, stages)))
        if prefix or suffix:
            return list(dict.fromkeys(stage for (_, checked), (_, _, stage) in zip(boxes, stages) if checked))

    selected: List[str] = []
    for mark_pos in mark_positions:
        selected_stage: Optional[str] = None
        for index, (start, _end, stage) in enumerate(stages):
            next_start = stages[index + 1][0] if index + 1 < len(stages) else len(normalized) + 1
            if start <= mark_pos < next_start:
                selected_stage = stage
                break

        if selected_stage is None:
            left_matches = [stage for start, end, stage in stages if end <= mark_pos]
            if left_matches:
                selected_stage = left_matches[-1]
            else:
                right_matches = [stage for start, _end, stage in stages if start > mark_pos]
                if right_matches:
                    selected_stage = right_matches[0]

        if selected_stage and selected_stage not in selected:
            selected.append(selected_stage)
    return selected


CP_PAGE_HEADER_KWS = (
    "控制计划",
    "控制计划种类",
    "控制计划编号",
    "零件编号",
    "零件名称",
    "合作伙伴编码",
    "主要小组",
    "主要联系人",
    "客户工程批准",
    "客户质量批准",
    "其他合作伙伴批准",
    "其他批准",
)


def cp_repeated_header(ws: Any, row: int) -> bool:
    """判断 row 是否为 PDF→Excel 转换后的重复页眉行。

    PDF 控制计划多页时，每页的标题块（控制计划、编号、零件信息、
    列标题等）被原样保留为 Excel 行。这些行不是数据行。

    检测策略：
    1. C1 单元格包含任一页眉关键词 → 是页眉行
    2. C1 包含 '零件／过程编号' 或 '零件/过程编号'（列标题行）
    3. 检查同行是否包含 '特殊特性分类'（列标题行）
    """
    c1_val = str(ws.cell(row=row, column=1).value or "").replace("\n", "").replace("\r", "").replace(" ", "").strip()
    # 策略 1: 页眉关键词
    for kw in CP_PAGE_HEADER_KWS:
        if kw in c1_val:
            return True
    # 策略 2: 列标题行
    if "零件" in c1_val and "过程" in c1_val and "编号" in c1_val:
        return True
    # 策略 3: 行内出现 '特殊特性分类' 或 '频率' 等列标题
    for c in range(2, min(ws.max_column + 1, 20)):
        cv = str(ws.cell(row=row, column=c).value or "").replace("\n", "").replace("\r", "").replace(" ", "")
        if "特殊特性分类" in cv or cv in ("容量", "频率", "编号"):
            return True
    return False


def stage_cells(sheet: Worksheet, rows: Sequence[int], *, max_columns: int) -> tuple[tuple[int, int, str], ...]:
    return tuple(
        (row, col, stage_text(raw))
        for row in rows
        if 1 <= row <= sheet.max_row
        for col in range(1, min(sheet.max_column, max_columns) + 1)
        if isinstance(raw := sheet.cell(row, col).value, str) and raw.strip() and sheet.cell(row, col).data_type != "e"
    )


def selected_stages(cells: Sequence[tuple[int, int, str]], *, header_check: bool = False, max_distance: int = 4) -> tuple[dict[str, tuple[tuple[int, int], ...]], bool, list[tuple[int, int, str]]]:
    marks = frozenset("■☑✓√") if header_check else CP_SELECTED_MARKS
    options = [(row, col, text) for row, col, text in cells if classify_stage(text) is not None]
    chosen: dict[str, tuple[tuple[int, int], ...]] = {}
    stray = False
    for row, col, text in cells:
        if not marks.intersection(text):
            continue
        same = selected_in_stage_cell(text)
        for label in same:
            chosen.setdefault(label, ((row, col),))
        if same and not header_check:
            continue
        candidates = [
            (abs(col - other_col), other_col, option)
            for other_row, other_col, raw in options
            if row == other_row and 0 < abs(col - other_col) <= max_distance and (option := classify_stage(raw)) is not None
        ]
        if not candidates and not same:
            stray = True
        nearest = min((distance for distance, _, _ in candidates), default=0)
        for distance, other_col, label in candidates:
            if header_check or distance == nearest:
                chosen.setdefault(label, ((row, col), (row, other_col)))
    return chosen, stray, options


def stage_graphic(carrier: CarrierWorkbook, sheet: Worksheet, options: Sequence[tuple[int, int, str]], optical: OpticalReads) -> tuple[bool | None, tuple[EvidenceSource, ...]] | None:
    """Read actual native checkbox graphics when exported text has no checked marks."""
    from documents.excel.legacy_shapes import option_boxes
    from documents.excel.loader import ExcelLoader
    from documents.excel.visual import has_region_graphics, renderable_xlsx
    from openpyxl.utils.cell import get_column_letter

    from audit.clauses import UnreadableOriginal
    from audit.contracts import AuditInput
    from audit.engine.checkers.excel_field_evidence import observe_excel_region
    from audit.models import coerce_locator
    from audit.tools.read import evidence_source

    if carrier.source_format == "pdf":
        return None
    try:
        content = carrier.doc.content
        if content.startswith(ExcelLoader.OLE_MAGIC):
            for row, col, _ in options:
                value = cell(carrier, sheet, row, col)
                labels = value.text.split()
                boxes = option_boxes(content, sheet.title, row) if len(labels) > 1 else None
                if boxes and len(boxes) == len(labels) and all(box.filled is not None for box in boxes):
                    return any(box.filled and classify_stage(label) == "production" for label, box in zip(labels, boxes)), (value.source,)
        normalized = renderable_xlsx(content)
        if not normalized.startswith(b"PK"):
            return None
        ranges = []
        for row, col, _ in options:
            area = merge_at(sheet, row, col)
            ranges.append((area.min_col, area.min_row, area.max_col, area.max_row) if area else (col, row, col, row))
        left = max(1, min(item[0] for item in ranges) - 1)
        selected_range = f"{get_column_letter(left)}{min(item[1] for item in ranges)}:{get_column_letter(max(item[2] for item in ranges))}{max(item[3] for item in ranges)}"
        if not has_region_graphics(normalized, sheet_name=sheet.title, cell_range=selected_range):
            return None
        fact = "production_stage_selected"
        expected = coerce_locator({"kind": "xlsx_field", "sheet": sheet.title, "cell_range": selected_range})
        observed = None
        if optical.supplied is None:
            located = []

            def witness(locator, excerpt, *, visual=False):
                if visual and locator.get("fact") == fact and locator.get("coverage") == "complete":
                    located.append(Read(locator["observed_value"], evidence_source(carrier.file_version_id, locator, excerpt, visual=True)))

            audit = AuditInput(audit_id=carrier.file_version_id, file_url=str(carrier.doc.path))
            selection = observe_excel_region(
                audit,
                sheet,
                selected_range,
                {fact: "生产、批量生产或SOP选项对应的复选框实际被勾选或填充；样件/试生产勾选不算，选项文字存在不代表已勾选。完整区域看清且生产框为空返回false，看不清返回null。"},
                ("样件", "样品", "试生产", "生产", "SOP", "Prototype", "Production", "Pre-launch"),
                cache={},
                witness=witness,
            )[fact]
            observed = next((x for x in located if x.raw is selection and x.source.locator == expected), None)
        bound = optical.bind(fact, lambda loc: loc == expected, observed)
        if isinstance(bound, Read) and (bound.raw is True or (bound.raw is False and carrier.source_format != "xls")):
            return bound.raw, (bound.source,)
        return None, (span(carrier, sheet, end=max(r[3] for r in ranges)),)
    except Exception as exc:
        raise UnreadableOriginal("原件阶段图形读取失败。", None) from exc


CP_EXTRA_INLINE = {
    "公司批准/日期": ("companyappr./date", "comparyappr./date"),
    "其它批准/日期（如需要）": ("otherappro./date(ifneed)",),
    "顾客工程批准/日期（如需要）": ("customerengneeringappro./date(ifneed)",),
    "顾客质量批准/日期（如需要）": ("customerqualityappro./date(ifneed)",),
}


def cp_header_locations(sheet: Worksheet) -> dict[str, list[tuple[int, int]]]:
    result: dict[str, list[tuple[int, int]]] = {}
    for physical in sheet.iter_rows():
        for item in physical:
            if item.value is None:
                continue
            text = stage_text(item.value)
            for role, aliases in CP_REQUIRED_HEADINGS.items():
                if (role not in result or role == "其它批准/日期（如需要）") and any(alias in text for alias in aliases):
                    result.setdefault(role, []).append((int(item.row), int(item.column)))
                    break
    return result


def cp_header_value(carrier: CarrierWorkbook, sheet: Worksheet, role: str, row: int, col: int) -> Cell:
    if role in CP_RIGHT_HEADINGS:
        return positioned_value(carrier, sheet, row, col)
    value = cell(carrier, sheet, row, col)
    text = stage_text(value.raw)
    prefix = next(alias for alias in CP_REQUIRED_HEADINGS[role] if alias in text)
    tail = text.partition(prefix)[2].lstrip(":：")
    for extra in CP_EXTRA_INLINE.get(role, ()):
        tail = tail.removeprefix(extra).lstrip(":：")
    return Cell(tail, value.source, value.unread)


BLANKS = ("none", "nan")

FLOW = PpapDocumentType.PROCESS_FLOW_CHART

PFMEA = PpapDocumentType.PFMEA

PFD_LEGENDS = ("制造", "运输", "存储", "检验", "返工", "报废")


@dataclass(frozen=True)
class Cell:
    raw: object
    source: EvidenceSource
    unread: bool = False
    number_format: str = ""

    @property
    def text(self) -> str:
        return "" if self.unread or self.raw is None else str(self.raw).strip()

    def present(self, blank_tokens: Sequence[str] = BLANKS) -> bool:
        return bool(self.text) and self.text.casefold() not in blank_tokens


def workbook(carrier: CarrierWorkbook):
    assert carrier.workbook is not None
    return carrier.workbook


def span(carrier: CarrierWorkbook, sheet: Worksheet, start: int = 1, end: int | None = None, left: int = 1, right: int | None = None) -> EvidenceSource:
    source = EvidenceSource(
        file_version_id=carrier.file_version_id,
        kind="structure",
        locator=ExcelRange(sheet=sheet.title, start=ref(start, left), end=ref(end or sheet.max_row, right or sheet.max_column)),
    )
    return carrier.translate_source(source)


def cell(carrier: CarrierWorkbook, sheet: Worksheet, row: int, col: int) -> Cell:
    raw = sheet.cell(row, col)
    text = "" if raw.value is None else str(raw.value)
    unread = raw.data_type == "e" or UNREADABLE in text or (raw.value is None and carrier.uncomputed(sheet, row, col))
    excerpt = text[:500]
    source = EvidenceSource(file_version_id=carrier.file_version_id, kind="structure", locator=ExcelCell(sheet=sheet.title, cell=ref(row, col)), excerpt=excerpt)
    if carrier.source_format in {"pdf", "docx"} and text.strip():
        mapped = carrier.try_translate_source(source)
        return Cell(raw.value, mapped if mapped is not None else carrier.file_scope(), unread or mapped is None, raw.number_format or "")
    return Cell(raw.value, carrier.translate_source(source, unread=unread or raw.value is None), unread, raw.number_format or "")


def find_label(sheet: Worksheet, aliases: Sequence[str], *, rows: int = 120, cols: int = 120, exact: bool = False) -> tuple[int, int] | None:
    keys = tuple(normalize_key(alias) for alias in aliases)
    for row in sheet.iter_rows(max_row=min(rows, sheet.max_row), max_col=min(cols, sheet.max_column)):
        for item in row:
            key = normalize_key(item.value)
            if key and any(key == alias if exact else alias in key for alias in keys):
                return (int(item.row), int(item.column))
    return None


def printed_sheets(carrier: CarrierWorkbook, names: Sequence[str]) -> tuple[Worksheet, ...]:
    """Match a printed heading, never a conversion tab or a reference in the body."""
    headings = {normalize_key(name) for name in names}

    def matches(sheet: Worksheet) -> bool:
        for row in sheet.values:
            words = {normalize_key(value) for value in row if value}
            if words:
                # The same title cell may start with a part number. Do not infer or validate that number here.
                return any(word == name or (word.endswith(name) and re.fullmatch(r"[a-z0-9]*\d[a-z0-9]*", word.removesuffix(name))) for word in words for name in headings)
        return False

    return tuple(sheet for sheet in workbook(carrier).worksheets if matches(sheet))


def _printed_sheet(carrier: CarrierWorkbook, names: Sequence[str]) -> Worksheet | None:
    candidates = printed_sheets(carrier, names)
    return candidates[0] if len(candidates) == 1 else None


def pfmea_sheet(carrier: CarrierWorkbook, *, fallback: bool = True) -> Worksheet | None:
    if carrier.source_format == "pdf":
        return _printed_sheet(carrier, ("PFMEA", "过程FMEA"))
    sheets = workbook(carrier).worksheets
    exact = next((sheet for sheet in sheets if sheet.title.strip().casefold() == "pfmea"), None)
    if exact is not None:
        return exact
    for key in ("pfmea", "过程fmea", "fmea") if fallback else ("pfmea", "过程fmea"):
        for sheet in sheets:
            name = sheet.title.casefold()
            if key in name and (not fallback or not any(skip in name for skip in ("sod", "准则", "criteria", "评分", "minutes", "remark"))):
                return sheet
    if fallback:
        return next((s for s in sheets if s.max_row > 5 and not any(token in s.title.casefold() for token in ("change", "log", "变更", "更新", "改进", "跟踪"))), None)
    return None


PFMEA_HEADINGS = {
    "公司名称": ("公司名称",),
    "车型项目": ("车型项目",),
    "零件名称": ("零件名称",),
    "零件号": ("零件号", "零件编号"),
    "制造地址": ("制造地址", "工程地点"),
    "PFMEA开始日期": ("pfmea开始日期",),
    "PFMEA修订日期": ("pfmea修订日期",),
    "跨职能团队": ("跨职能团队", "跨功能团队"),
}


def flow_sheet(carrier: CarrierWorkbook) -> Worksheet | None:
    if carrier.source_format == "pdf":
        return _printed_sheet(carrier, FLOW_NAMES)
    sheets = workbook(carrier).worksheets
    for names in (("过程流程图",), ("pfd", "pfc"), ("process flow",)):
        match = next((s for s in sheets if any(token in s.title.casefold() for token in names)), None)
        if match is not None:
            return match
    return None


def cp_sheet(carrier: CarrierWorkbook) -> Worksheet | None:
    sheets = workbook(carrier).worksheets
    return next((s for s in sheets if "控制计划" in s.title or "controlplan" in normalize_key(s.title)), None) or next(
        (s for s in sheets if find_label(s, ("控制计划", "control plan"), rows=10, cols=10) is not None),
        None,
    )


def scl_sheet(carrier: CarrierWorkbook) -> Worksheet | None:
    if carrier.source_format == "pdf":
        return _printed_sheet(carrier, ("特殊特性清单",))
    return next((s for s in workbook(carrier).worksheets if "特殊特性清单" in s.title), None)


CP_FIELDS = {
    "operation_no": [
        "工序号",
        "工序编号",
        "零件/过程号码",
        "零件/工序号",
        "零件/过程编号",
        "operation no",
        "process no",
        "Part / Process Number",
        "Part/Process Number",
    ],
    "operation_name": [
        "工序名称",
        "工序内容",
        "过程名称",
        "工序名称/操作描述",
        "过程名称/操作描述",
        "operation name",
        "process name",
        "Process Name / Operation Description",
    ],
    "special_characteristic": [
        "特殊特性分类",
        "特殊特性",
        "special characteristic",
        "Special Char. Class",
    ],
    "control_method": ["控制方法", "control method", "管控方法", "Control Method"],
    "sample_size": ["样本容量", "样本量", "数量", "sample size", "sample", "Size"],
    "frequency": ["频率", "频次", "frequency", "freq", "Freq."],
    "measurement_technique": [
        "评价测量技术",
        "测量技术",
        "measurement technique",
        "Evaluation / Measurement Technique",
    ],
    "product": ["产品", "Product"],
    "process": ["过程", "Process"],
    "spec_tolerance": [
        "产品/工序规范/公差",
        "产品/过程规范/公差",
        "规范/公差",
        "Product / Process Specification",
        "Specification/Tolerance",
    ],
}

PFMEA_FLOW_FIELDS = {
    "operation_name": FLOW_FIELDS["operation_name"],
    "product_char_type": ["产品特性类别", "产品特性"],
    "process_char_type": ["过程特性类别", "过程特性"],
}

PFMEA_SELF_FIELDS = {
    "process_step": [
        "过程步骤",
        "过程项目",
        "过程项功能",
        "Process Step",
        "Process Item",
    ],
    "special_char": ["特殊特性", "Special Characteristic", "特殊特性分类"],
}


CP_REQUIRED_HEADINGS = {
    "控制计划类型": ("控制计划类型", "样件sample", "试生产pre-launch", "生产production", "prototype", "pre-launch", "production"),
    "控制计划编号": ("控制计划编号",),
    "联系人/电话": ("联系人contact/电话phone",),
    "编制日期": ("日期date（编制compi.）", "日期date(编制compi.)"),
    "修订日期": ("日期date（修订update）", "日期date(修订", "修订日期"),
    "版本": ("版本rev.",),
    "页数": ("页数（pp.）", "页数(pp.)"),
    "页码": ("页码（p.）", "页码(p.)"),
    "零件号": ("零件号partnumber",),
    "零件名称": ("零件名称partname",),
    "多功能小组": ("多功能小组mulfunctionteam",),
    "公司": ("公司company",),
    "公司代码": ("公司代码companycode",),
    "公司批准/日期": ("公司批准/日期",),
    "其它批准/日期（如需要）": ("其它批准/日期（如需要）", "其它批准/日期(如需要)", "其他批准/日期（如需要）", "其他批准/日期(如需要)"),
    "顾客工程批准/日期（如需要）": ("顾客工程批准/日期(如需要）", "顾客工程批准/日期（如需要）", "顾客工程批准/日期(如需要)"),
    "顾客质量批准/日期（如需要）": ("顾客质量批准/日期(如需要)", "顾客质量批准/日期（如需要）"),
}

CP_RIGHT_HEADINGS = {"控制计划编号", "联系人/电话", "编制日期", "修订日期", "页数", "页码"}


def file_source(carrier: CarrierWorkbook) -> EvidenceSource:
    if carrier.workbook is not None and carrier.source_format != "pdf" and carrier.workbook.worksheets:
        return span(carrier, carrier.workbook.worksheets[0])
    return carrier.file_scope()
