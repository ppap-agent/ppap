"""Read a bounded snapshot of original cells, text, drawings and their locations."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import date, datetime, time
from functools import cached_property, lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from documents.excel.drawing_anchors import worksheet_markup
from documents.read_limits import ReadLimits, preflight, within
from documents.table.address import ref

if TYPE_CHECKING:
    from documents.files.printed import PrintedText


@dataclass(frozen=True)
class Original:
    """A source document with an identity for citations. Read its bytes or structure on demand."""

    file_version_id: str
    path: Path

    @cached_property
    def read_cache(self) -> dict[tuple, bytes]:
        """Bounded reader observations scoped to this frozen original, never conclusions or clause witnesses."""
        return {}

    @cached_property
    def rendered_regions(self) -> dict[tuple, tuple[bytes, int, int]]:
        """Rendered pixels and dimensions; retain no model observations or document handles."""
        return {}

    @cached_property
    def printed_page(self) -> Callable[[int], PrintedText | None]:
        """Keep only the latest cited page. Never keep the PDF handle or render other pages."""
        import fitz

        from documents.files.printed import PrintedText

        path = self.path

        @lru_cache(maxsize=1)
        def read(number: int) -> PrintedText | None:
            with fitz.open(path) as document:
                if document.needs_pass or not 1 <= number <= document.page_count:
                    return None
                page = document[number - 1]
                page.set_rotation(0)
                return PrintedText(page)

        return read

    @cached_property
    def content(self) -> bytes:
        return self.path.read_bytes()

    @cached_property
    def snapshot(self) -> dict[str, Any]:
        return snapshot(self.path)


def digest(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def scalar(value: Any) -> Any:
    return value.isoformat() if isinstance(value, (date, datetime, time)) else value


def active_text(element: Any, *, skip_tables: bool = False) -> str:
    """Read direct OOXML deletions/strikes; inherited style review remains explicit."""
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

    def visit(node: Any) -> str:
        if skip_tables and node.tag == ns + "tbl":
            return ""
        if node.tag == ns + "del":
            return ""
        if node.tag == ns + "r":
            for name in ("strike", "dstrike"):
                mark = node.find(f"{ns}rPr/{ns}{name}")
                if mark is not None and mark.get(ns + "val", "true") not in ("0", "false", "off"):
                    return ""
        if node.tag == ns + "t":
            return str(node.text or "")
        if node.tag in (ns + "br", ns + "cr", ns + "tab"):
            return "\n" if node.tag != ns + "tab" else "\t"
        return "".join(visit(child) for child in node) + ("\n" if node.tag == ns + "p" else "")

    return visit(element).strip()


def check_snapshot_size(result: dict[str, Any], limits: ReadLimits) -> None:
    output_size = 0
    for chunk in json.JSONEncoder(ensure_ascii=False).iterencode(result):
        output_size += len(chunk.encode("utf-8"))
        within(output_size, limits.output_bytes, "snapshot bytes")


def snapshot(path: str | Path, *, limits: ReadLimits | None = None) -> dict[str, Any]:
    path = Path(path)
    limits = limits or ReadLimits()
    preflight(path, limits)
    visited_cells = 0
    suffix = path.suffix.lower()
    result: dict[str, Any] = {"source": {"file": path.name, "sha256": digest(path), "format": suffix}, "reader_parameters": dict(vars(limits)), "tables": [], "limitations": []}
    if suffix in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook
        from openpyxl.worksheet.formula import ArrayFormula, DataTableFormula

        markup = worksheet_markup(path, limits)
        with ExitStack() as stack:
            values = stack.enter_context(closing(load_workbook(path, data_only=True)))
            formulas = stack.enter_context(closing(load_workbook(path, data_only=False)))
            within(len(values.worksheets), limits.tables, "tables")
            for sheet in values.worksheets:
                visited_cells += sheet.max_row * sheet.max_column
                within(visited_cells, limits.cells, "cell visits")
                within(len(sheet.merged_cells.ranges), limits.merges, "merges")
                table: dict[str, Any] = {"id": sheet.title, "rows": sheet.max_row, "cols": sheet.max_column, "cells": {}, "merges": [], "hidden_rows": [], "hidden_columns": []}
                native = markup[sheet.title]
                for row in formulas[sheet.title]:
                    for cell in row:
                        if cell.value is None or cell.coordinate in native.rich_placeholders:
                            continue
                        value = scalar(sheet[cell.coordinate].value)
                        item: dict[str, Any] = {"value": value, "state": "known"}
                        if cell.data_type == "f":
                            formula = cell.value
                            if isinstance(formula, (ArrayFormula, DataTableFormula)):
                                # These are formula descriptors, not scalar cell
                                # values. Match openpyxl's native OOXML writer.
                                item["formula"] = formula.text if isinstance(formula, ArrayFormula) else None
                                item["formula_attributes"] = dict(formula)
                            else:
                                item["formula"] = formula
                            if value is None:
                                if cell.coordinate in native.empty_string_results:
                                    item["value"] = ""
                                else:
                                    item["state"] = "unknown_formula_cache"
                        if sheet[cell.coordinate].data_type == "e":
                            item["state"] = "unknown_excel_error"
                        table["cells"][cell.coordinate] = item
                table["merges"] = [[m.min_row, m.min_col, m.max_row, m.max_col] for m in sheet.merged_cells.ranges]
                table["hidden_rows"] = [r for r, dim in sheet.row_dimensions.items() if dim.hidden]
                table["hidden_columns"] = [c for c, dim in sheet.column_dimensions.items() if dim.hidden]
                for visual in native.drawings:
                    if visual["kind"] == "sheet_background":
                        table["background"] = visual
                        continue
                    table.setdefault("visual_evidence", []).append(visual)
                    # A foreground object can extend beyond the last stored scalar cell.
                    if visual["range"] is not None:
                        table["rows"] = max(table["rows"], visual["range"][2])
                        table["cols"] = max(table["cols"], visual["range"][3])
                    elif "from" in visual:
                        table["rows"] = max(table["rows"], visual["from"]["row"])
                        table["cols"] = max(table["cols"], visual["from"]["column"])
                result["tables"].append(table)
        result["limitations"] = [
            "Uninterpreted visual sources remain unknown on overlapping empty cells. Two-cell anchors whose offsets fit the measured cells have exact cell coverage; "
            "other cell-anchored objects cover every cell they can reach, and placements without cells affect empty cells on their worksheet. "
            "Linked external images are not fetched; local caches remain source references. "
            "Only integer EMU offsets are supported. Formula caches are not recalculated."
        ]
    elif suffix == ".xls":
        import xlrd

        book = xlrd.open_workbook(str(path), formatting_info=True)
        within(book.nsheets, limits.tables, "tables")
        for xls_sheet in book.sheets():
            visited_cells += xls_sheet.nrows * xls_sheet.ncols
            within(visited_cells, limits.cells, "cell visits")
            within(len(xls_sheet.merged_cells), limits.merges, "merges")
            table = {"id": xls_sheet.name, "rows": xls_sheet.nrows, "cols": xls_sheet.ncols, "cells": {}, "merges": [[r1 + 1, c1 + 1, r2, c2] for r1, r2, c1, c2 in xls_sheet.merged_cells]}
            for xls_row in range(xls_sheet.nrows):
                for column in range(xls_sheet.ncols):
                    xls_cell = xls_sheet.cell(xls_row, column)
                    if xls_cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                        continue
                    value = xls_cell.value
                    if xls_cell.ctype == xlrd.XL_CELL_DATE:
                        value = xlrd.xldate_as_datetime(value, book.datemode).isoformat()
                    elif xls_cell.ctype == xlrd.XL_CELL_BOOLEAN:
                        value = bool(value)
                    table["cells"][ref(xls_row + 1, column + 1)] = {"value": value, "state": "unknown_excel_error" if xls_cell.ctype == xlrd.XL_CELL_ERROR else "known", "source_type": xls_cell.ctype}
            result["tables"].append(table)
        result["limitations"] = ["XLS exposes cached values; formula freshness and embedded objects are not verified."]
    elif suffix == ".docx":
        from docx import Document
        from docx.oxml.ns import qn
        from docx.table import Table

        document = Document(str(path))
        for paragraph_count, _ in enumerate(document.element.body.iter(qn("w:p")), 1):
            within(paragraph_count, limits.paragraphs, "paragraphs")
        result["paragraphs"] = [{"location": f"paragraph:{i + 1}", "text": active_text(p._p)} for i, p in enumerate(document.paragraphs)]
        cell_locations: dict[Any, dict[str, str]] = {}
        # Tables are numbered in physical XML order. A nested
        # table is a distinct source, not text repeated in its enclosing cell.
        for i, table_element in enumerate(document.element.body.iter(qn("w:tbl")), 1):
            within(i, limits.tables, "tables")
            word_table = Table(table_element, document._body)
            visited_cells += len(word_table.rows) * len(word_table.columns)
            within(visited_cells, limits.cells, "cell visits")
            # Keep physical indices and budgets, but do not revive deleted
            # tables by reading cells without their enclosing revision markup.
            if any(ancestor.tag == qn("w:del") for ancestor in table_element.iterancestors()):
                continue
            data: dict[str, Any] = {"id": f"table:{i}", "rows": len(word_table.rows), "cols": 0, "cells": {}, "merges": []}
            parent = table_element.getparent()
            while parent is not None and parent.tag != qn("w:tc"):
                parent = parent.getparent()
            if parent is not None:
                if parent not in cell_locations:
                    raise ValueError("Nested table is inside an unobserved Word cell")
                data["parent_cell"] = cell_locations[parent]
            anchors: dict[Any, str] = {}
            for r, word_row in enumerate(word_table.rows, 1):
                data["cols"] = max(data["cols"], len(word_row.cells))
                for c, word_cell in enumerate(word_row.cells, 1):
                    address = ref(r, c)
                    anchor = anchors.setdefault(word_cell._tc, address)
                    value = active_text(word_cell._tc, skip_tables=True) if anchor == address else data["cells"][anchor]["value"]
                    data["cells"][address] = {"value": value, "state": "known", "anchor": anchor}
                    cell_locations.setdefault(word_cell._tc, {"table": data["id"], "cell": anchor})
            result["tables"].append(data)
        result["limitations"] = ["Direct strike/deletion markup excluded; inherited styles, drawings and document headers/footers need separate inspection when relevant."]
    elif suffix == ".pdf":
        from documents.pdf.observations import snapshot_pdf

        raw = path.read_bytes()
        within(len(raw), limits.source_bytes, "source bytes")
        if hashlib.sha256(raw).hexdigest() != result["source"]["sha256"]:
            raise ValueError("PDF source changed during snapshot")
        result.update(snapshot_pdf(raw, limits))
    else:
        raise ValueError(f"Unsupported input format: {suffix}")
    check_snapshot_size(result, limits)
    return result
