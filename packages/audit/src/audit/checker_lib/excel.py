"""Workbook loading and cell coordinates. Business checks stay in the leaf."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from documents.contracts import FileRef
from documents.conversion import load_workbook_auto as load_workbook_pipeline
from documents.excel import ExcelLoader, ExcelLoadOptions, load_excel_workbook
from documents.table.address import ref
from openpyxl import Workbook
from openpyxl.worksheet.worksheet import Worksheet

from audit.models import EvidenceSource, ExcelCell
from audit.tools.audit_ir import RawFact, Read, Unread
from audit.tools.scan_transcription import UNREADABLE

if TYPE_CHECKING:
    from audit.tools.carrier_proofs import CarrierWorkbook

logger = logging.getLogger(__name__)


def load_workbook(path: str, *, formulas: bool = False) -> Workbook:
    """Open a workbook. ``formulas=True`` keeps formula text instead of cached values."""
    if formulas:
        return ExcelLoader.load_workbook(path, ExcelLoadOptions(data_only=False))
    return load_excel_workbook(path)


def load_workbook_auto(file_url: str) -> Workbook:
    try:
        from audit.engine.runtime import get_runtime

        runtime = get_runtime()
        if runtime is not None:
            workbook = runtime.load_workbook_auto(FileRef(location=file_url))
        else:
            workbook = load_workbook_pipeline(
                file_url,
                enable_cache=True,
                cleanup=True,
            )
        if not isinstance(workbook, Workbook):
            raise TypeError(f"Expected openpyxl Workbook, got {type(workbook).__name__}")
        return workbook
    except Exception as exc:
        logger.warning("关联资料加载失败: %s", type(exc).__name__)
        raise OSError("本轮冻结关联资料无法读取，不能完成本项核对。") from None


def original_fact(carrier: CarrierWorkbook, fact: RawFact[object]) -> RawFact[object]:
    if carrier.source_format in {"docx", "pdf"}:
        return carrier.translate_fact(fact)
    if isinstance(fact, Unread) and fact.source is not None:
        return Unread(fact.reason, fact.source.model_copy(update={"excerpt": ""}))
    if isinstance(fact, Read) and carrier.try_translate_source(fact.source) is None:
        # A worksheet value alone cannot establish what was written in a cell covered by artwork.
        return Unread("原件单元格的内容未能核实", fact.source.model_copy(update={"excerpt": ""}))
    return fact


def read_cell(carrier: CarrierWorkbook, sheet: Worksheet, row: int, col: int, *, inherit_merge: bool = False) -> Read[object] | Unread:
    if inherit_merge:
        bounds = merge_bounds(sheet, row, col)
        row, col = bounds[:2]
    cell = sheet.cell(row, col)
    value = cell.value
    source = EvidenceSource(file_version_id=carrier.file_version_id, kind="structure", locator=ExcelCell(sheet=sheet.title, cell=ref(row, col)), excerpt=("" if value is None else str(value))[:500])
    if cell.data_type == "e" or value is None and carrier.uncomputed(sheet, row, col):
        reason = "单元格没有可核对的计算结果"
    elif isinstance(value, str) and UNREADABLE in value:
        reason = "单元格文字看不清"
    else:
        translated = original_fact(carrier, Read("" if value is None else value, source))
        assert isinstance(translated, (Read, Unread))
        return translated
    original = carrier.try_translate_source(source) if carrier.source_format in {"pdf", "docx"} else source
    return Unread(reason, original)


def merge_bounds(sheet: Worksheet, row: int, col: int) -> tuple[int, int, int, int]:
    for merged in sheet.merged_cells.ranges:
        if merged.min_row <= row <= merged.max_row and merged.min_col <= col <= merged.max_col:
            return merged.min_row, merged.min_col, merged.max_row, merged.max_col
    return row, col, row, col
