"""UAES simple records on the shared rule engine; textual labels never prove signatures or seals.

Spreadsheets and PDFs are read as workbooks (a PDF also by its text layer). A DOCX original is
read only by the snapshot reader, so each record keeps that reader as its DOCX carrier
(``Uaes...DocxAgent``); the leaves bind it to ``.docx``.
"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path
from typing import Any

from audit.checker_lib.excel_agent import rule
from audit.engine.rule_engine import Cell, RuleContext, Sheet

from .excel import UaesExcelAgent, compact, unable
from .native import UaesSourceAgent
from .resources import combine
from .resources import records as resources

# A leading area number: "1. 基本信息", "2、分供方追溯", "(3)生产过程追溯".
_NUMBERING = re.compile(r"^[\(（]?\d+[\.．、\)）]?")


def _marks(text: str, positive: str, negative: str) -> tuple[bool, bool]:
    """Whether a mark right before or after each option selects it in `text`.

    The negative option writes the positive one ("未通过" holds "通过"), so the positive one is looked
    for only outside the negative one: "未通过√" selects 未通过 alone. Options written box-first
    ("□通过 ☑未通过") take only the mark before them, and box-last ones only the mark after them."""
    text = "".join(str(text).split())
    marks = f"[{resources.SELECTED}]"
    boxes = resources.SELECTED + resources.UNSELECTED
    before, after = text[:1] in boxes, text[-1:] in boxes
    if before == after:
        before = after = True

    def marked(option: str, written: str) -> bool:
        return bool(before and re.search(f"{marks}{option}", written) or after and re.search(f"{option}{marks}", written))

    return marked(positive, text.replace(negative, "\0")), marked(negative, text)


def _lab_reminder(group_context: Any) -> str:
    """The clause's reminder when the round also holds a part design verification report."""
    if group_context and any(any(term in str(item.file_metadata.get("original_filename", "")) for term in resources.LAB_REPORT_NAMES) for item in group_context.by_audit_id.values()):
        return "同批有试验或验证报告，请比对测试机构。"
    return ""


class UaesRecordAgent(UaesExcelAgent):
    """A UAES record read from its own original; every cell it relies on is evidence of that original."""

    # Leaves bind each clause to its method by the clause's own ID, never by position.
    SOURCE_CLAUSE_IDS = True
    DOCUMENT_MODULE: Any = resources.TEXT
    EXTRA_RESOURCE = combine(resources.NO_TABLE)

    def _finalize_audit_result(self, result: Any, *, rule_no: int, phase: Any, ctx: RuleContext | None = None) -> Any:
        result = super()._finalize_audit_result(result, rule_no=rule_no, phase=phase, ctx=ctx)
        if result.evidence is not None:
            return result
        from audit.contracts import AuditEvidence, EvidenceDiagnostic

        suffix: Any = Path(str(self.audit_file.file_url)).suffix.lower().lstrip(".")
        # Nothing was read: an explicit empty evidence, so no reader can mistake it for a read.
        evidence = AuditEvidence(
            required="structure_or_visual",
            used="none",
            source_format=suffix,
            prepared_format=suffix,
            diagnostics=(EvidenceDiagnostic(code="uaes_source_fact", stage="evaluation", severity="info", message="客户原始条款的实际执行结果；未知事实未转为通过。"),),
        )
        return result.model_copy(update={"evidence": evidence})

    @staticmethod
    def sheets(ctx: RuleContext) -> list[Sheet]:
        return [Sheet(ctx, ws) for ws in ctx.workbook.worksheets]

    @classmethod
    def cells(cls, sheet: Sheet, *, row_min: int = 1, row_max: int | None = None) -> list[Cell]:
        """Filled cells (merged areas by their anchor), without counting them as read."""
        rows, columns = cls.extent(sheet)
        return sheet.scan_non_empty(row_min=row_min, row_max=min(row_max or rows, rows), col_min=1, col_max=columns)

    @staticmethod
    def text(cell: Cell) -> str:
        """A cell's comparable text, without counting it as read; `cell.value()` records the read."""
        return compact(cell.ws.cell(cell.row_index, cell.col_index).value)

    def find(self, ctx: RuleContext, phrase: str, *, row_max: int | None = None) -> Cell | None:
        """The first cell whose text contains `phrase`; it becomes evidence."""
        wanted = compact(phrase)
        for sheet in self.sheets(ctx):
            for cell in self.cells(sheet, row_max=row_max):
                if wanted in self.text(cell):
                    cell.value()
                    return cell
        return None

    def mentioned(self, ctx: RuleContext, phrase: str) -> bool:
        """Whether a cell or the PDF text layer of the original writes `phrase`."""
        return self.find(ctx, phrase) is not None or self.pdf_mentions(phrase)

    def unseen(self) -> str | None:
        """What of the original the reader cannot see as text, if anything."""
        path = str(self.audit_file.file_url)
        suffix = Path(path).suffix.lower()
        if suffix == ".pdf":
            import fitz

            with fitz.open(path) as document:
                blank = [str(page.number + 1) for page in document if not page.get_text().strip()]
                pictured = [str(page.number + 1) for page in document if page.get_images()]
            if blank:
                return f"原件第{'、'.join(blank)}页没有文字层"
            if pictured:
                return f"原件第{'、'.join(pictured)}页含图片"
            return None
        if suffix == ".xls":
            return "xls原件中的图片和文本框未能读取"
        if suffix in {".xlsx", ".xlsm"}:
            with zipfile.ZipFile(path) as archive:
                if any(name.startswith(("xl/drawings/", "xl/media/")) for name in archive.namelist()):
                    return "原件含图片或文本框，其中的文字未能读取"
        return None

    def absent(self, what: str) -> tuple[str, str]:
        """NG for a missing fact when the whole original was read as text; else a reading gap."""
        if reason := self.unseen():
            raise unable(f"原件文字中未读到{what}；{reason}，需人工复核。")
        return "NG", f"原件中没有{what}。"

    def choice(self, ctx: RuleContext, label: str) -> str | None:
        """The text written after `label`: in its own cell after the label, and in the cells right of it."""
        wanted = compact(label)
        for sheet in self.sheets(ctx):
            for cell in self.cells(sheet):
                own = self.text(cell)
                if not own.startswith(wanted):
                    continue
                cell.value()
                right = [other for other in self.cells(sheet, row_min=cell.row_index, row_max=cell.row_index) if other.col_index > cell.col_index]
                for other in right:
                    other.value()
                return own[len(wanted) :] + "".join(self.text(other) for other in right)
        return None

    def titled(self, ctx: RuleContext, phrase: str, *, block: str = "") -> bool:
        """`phrase` as a title: a sheet name, a cell of a sheet's first rows, or the opening text of a PDF.

        `block` is a body heading that repeats the title words; it is not the title."""
        wanted, block = compact(phrase), compact(block)

        def holds(text: str) -> bool:
            return wanted in (text.replace(block, "") if block else text)

        for sheet in self.sheets(ctx):
            if holds(compact(sheet.title)):
                return True
            for cell in self.cells(sheet, row_max=8):
                if holds(self.text(cell)):
                    cell.value()
                    return True
        if str(self.audit_file.file_url).lower().endswith(".pdf"):
            import fitz

            with fitz.open(str(self.audit_file.file_url)) as document:
                opening = "".join(item[4] for item in document[0].get_text("blocks")[:3]) if len(document) else ""
            return holds(compact(opening))
        return False


class UaesControlledDocumentAgent(UaesRecordAgent):
    """A controlled stamp is an image fact: no table of the original is read, so a DOCX original is read as well."""

    SUPPORTED_EXTENSIONS = frozenset({".xlsx", ".xls", ".xlsm", ".docx", ".pdf"})
    TABLES = False

    @rule("原件实际受控章")
    def rule_1(self, ctx: RuleContext):
        return self.stamp()


class UaesDocxAgent(UaesSourceAgent):
    """A DOCX original: only the snapshot reader reads Word paragraphs, so these carriers keep it."""

    SUPPORTED_EXTENSIONS = frozenset({".docx"})
