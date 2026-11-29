"""UAES U11: sample stage history, UAES v1.0 (SSH:1, SSH:2).

The original is read as tables (a spreadsheet's cells, a PDF's converted tables); every verdict is decided in code
over the header and row cells it reads. A scanned PDF is not read.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any, Iterator

from documents.files.text_rows import scanned_pages
from documents.original import Original

from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.resources import PER_PAGE, STITCHED, combine
from audit.checker_lib.uaes.tables import HOLLOW, cell_text, cited_cell, filled_cells, sheet_extent
from audit.clauses import UnreadableOriginal, Verdict, unable
from audit.contracts import AuditEvidence, EvidenceSource
from audit.engine.rule_engine import RuleContext, Sheet
from audit.tools.compare import compact
from audit.tools.read import FormInputError, evidence_source, table_view, worksheets

# SSH:1: the five fields of the 工程更改一览表 and the spellings taken as the same field ("含义相近的，按满足要求处理";
# the clause names "变更说明""更改日期""修订记录" as such spellings, and 日期/变更时间/变更日期 for 时间).
FIELDS = {
    "项目": ("项目",),
    "零件号": ("零件号", "件号", "零件编号", "物料号", "物料编号", "partno", "partnumber"),
    "变更内容简述": ("变更内容", "更改内容", "变更说明", "更改说明", "变更描述", "更改描述", "修订记录", "修订内容"),
    "变更原因": ("变更原因", "更改原因", "修改原因", "修订原因"),
    "时间": ("时间", "日期"),
}


# Column names the clause hands to a person when a field is not found ("变更履历""其他""备注" and the like).
UNSURE = ("履历", "其他", "其它", "备注")


# SSH:2: the five dimensions and the column names the clause maps to each.
DIMENSIONS = {
    "批次": ("批次", "样件编号", "试制批号"),
    "数量": ("数量", "送样件数"),
    "送样日期": ("日期", "时间", "送样日"),
    "交付目的": ("变更内容", "设变说明", "目的"),
    "工程设变状态": ("设变状态", "更改状态"),
}


SAMPLE_TABLE = ("样品提交履历", "送样履历")


HISTORY_TITLE = "工程更改一览表"


def _hits(text: str, words: tuple[str, ...]) -> bool:
    return any(compact(word) in text for word in words)


def sample_date(value: Any) -> date | None:
    from audit.engine.checkers.date_utils import normalize_excel_date

    if hasattr(value, "date") and callable(value.date):
        return value.date()
    if isinstance(value, date):
        return value
    text = unicodedata.normalize("NFKC", str(value)).strip()
    match = re.fullmatch(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?", text)
    if match:
        try:
            return date(*(int(part) for part in match.groups()))
        except ValueError:
            return None
    found = normalize_excel_date(value)
    return found if isinstance(found, date) else None


@dataclass
class HistoryHeader:
    sheet: Sheet
    row: int
    columns: dict[str, list[tuple[int, str]]]
    written: list[tuple[int, str]]

    def description(self, carrier: str) -> str:
        return f"{carrier}“{self.sheet.title}”第{self.row}行表头（{'、'.join(text for _, text in self.written)}）"


@dataclass
class DeliveryRecords:
    count: int = 0
    blank: list[Place] = field(default_factory=list)
    placeholder: list[Place] = field(default_factory=list)
    future: list[Place] = field(default_factory=list)
    invalid_date: tuple[int, str] | None = None
    unclear_boundary: int | None = None


@dataclass
class HistoryTables:
    """The inspected original, with the header cells and row findings this clause cites."""

    doc: Original
    scope: RuleContext
    sheets: list[Sheet]
    conversion: AuditEvidence | None
    limitation: str
    citations: list[EvidenceSource] = field(default_factory=list)

    def cite(self, sheet: Sheet, row: int, column: int) -> None:
        if self.doc.path.suffix.lower() == ".pdf":
            return
        locator, value = cited_cell(self.scope, sheet.ws, row, column)
        source = evidence_source(self.doc.file_version_id, locator, " ".join(("" if value is None else str(value)).split()))
        if len(self.citations) < 40 and source not in self.citations:
            self.citations.append(source)
            self.scope.record_execution()

    def named(self, place: Place) -> str:
        if place.cell is not None:
            self.cite(*place.cell)
        return str(place)

    def conclude(self, assess: Callable[[str, AuditEvidence | None], Verdict], reason: str) -> Verdict:
        evidence = self.conversion
        if self.citations:
            suffix: Any = self.doc.path.suffix.lower()[1:]
            evidence = AuditEvidence(required="structure_or_visual", used="structure", source_format=suffix, prepared_format=suffix, sources=tuple(self.citations))
        verdict = assess(reason, evidence)
        if verdict.status == "PASS" and self.limitation:
            verdict = unable(f"{verdict.reason}；{self.limitation}", evidence)
        return replace(verdict, scope=self.scope, priority="P1")

    def titled(self, words: tuple[str, ...]) -> bool:
        return any(_hits(compact(sheet.title), words) or any(_hits(compact(cell_text(cell)), words) for cell in filled_cells(sheet)) for sheet in self.sheets)

    def header(self, names: dict[str, tuple[str, ...]], titled: tuple[str, ...]) -> HistoryHeader | None:
        """The header row, under a title of `titled` (in the sheet name or a cell above), naming most of `names`:
        (sheet, row, name -> [(column, written header)])."""
        best = None
        for sheet in self.sheets:
            cells = [(cell.row_index, cell.col_index, cell_text(cell)) for cell in filled_cells(sheet)]
            first_title = 0 if _hits(compact(sheet.title), titled) else min((row for row, _, value in cells if _hits(compact(value), titled)), default=None)
            if first_title is None:
                continue
            rows: dict[int, dict[str, list[tuple[int, str]]]] = {}
            for row, column, value in cells:
                text = compact(value)
                if row < first_title or not text or len(text) > 30:
                    continue
                for name, words in names.items():
                    if _hits(text, words):
                        rows.setdefault(row, {}).setdefault(name, []).append((column, value))
            for row, mapped in rows.items():
                if best is None or len(mapped) > len(best[2]):
                    best = (sheet, row, mapped)
        if best is None:
            return None
        sheet, row, mapped = best
        written = [(cell.col_index, cell_text(cell)) for cell in filled_cells(sheet, row_min=row, row_max=row)]
        for column, _ in written:
            self.cite(sheet, row, column)
        return HistoryHeader(sheet, row, mapped, written)

    def records(self, header: HistoryHeader, *, date_field: str, count_field: str, text_field: str, placeholders: set[str], today: date) -> DeliveryRecords:
        """Read only delivery records, ending at a signature block or an uncertain boundary."""
        sheet, mapped = header.sheet, header.columns
        records = DeliveryRecords()
        last, _width = sheet_extent(sheet)
        for index in range(header.row + 1, last + 1):
            sign_off = self.sign_off_row(sheet, index, mapped, date_field=date_field, count_field=count_field, text_field=text_field)
            if sign_off is not False:
                if sign_off is None:
                    records.unclear_boundary = index
                break
            entries = [(name, column, sheet.cell(index, column)) for name, columns in mapped.items() for column, _text in columns]
            if not any(cell.has_data() for _name, _column, cell in entries):
                continue
            records.count += 1
            for name, column, cell in entries:
                value = cell.value()
                text = unicodedata.normalize("NFKC", "" if value is None else str(value)).strip()
                if not text or text in HOLLOW:
                    records.blank.append(Place.of(f"第{index}行{name}", sheet, index, column))
                elif compact(text) in placeholders:
                    records.placeholder.append(Place.of(f"第{index}行{name}“{text}”", sheet, index, column))
                elif name == date_field:
                    day = sample_date(value)
                    if day is None:
                        self.cite(sheet, index, column)
                        if records.invalid_date is None:
                            records.invalid_date = (index, text)
                        continue
                    if day > today:
                        records.future.append(Place.of(f"第{index}行{name}{day.isoformat()}晚于审核基准日{today.isoformat()}", sheet, index, column))
        return records

    def sign_off_row(self, sheet: Sheet, row: int, mapped: dict[str, list[tuple[int, str]]], *, count_field: str, date_field: str, text_field: str) -> bool | None:
        cells = filled_cells(sheet, row_min=row, row_max=row)
        roles: set[str] = set()
        awaiting_value = False
        explicit_label = False
        for cell in cells:
            if caption := _SIGNER.fullmatch(compact(cell_text(cell))):
                roles.add(caption["role"])
                awaiting_value = not caption["value"]
                explicit_label |= bool(caption["value"] or caption["qualifier"])
            elif awaiting_value:
                awaiting_value = False
            else:
                return False
        if not roles:
            return False
        # A quantity or delivery date in its own column corroborates a record, not a signature/name pair.
        if any(re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", cell_text(sheet.cell(row, col))) for col, _ in mapped[count_field]):
            return False
        if any(sample_date(sheet.cell(row, col).value()) is not None for col, _ in mapped[date_field]):
            return False
        for cell in cells:
            self.cite(sheet, row, cell.col_index)
        if len(roles) == 1:
            in_purpose = cells[0].col_index in {col for col, _ in mapped[text_field]}
            if in_purpose and not explicit_label:
                return False  # A bare delivery purpose is still data, even if the record is incomplete.
            if in_purpose or not explicit_label:
                return None  # One ambiguous caption neither proves a footer nor establishes a deficient record.
        return True


_SIGNER = re.compile(r"(?P<role>编制|校对|审核|批准|prepared|checked|approved)(?P<qualifier>人|by)?(?:[:;](?P<value>.+))?")


@contextmanager
def read_history(doc: Original) -> Iterator[HistoryTables | Verdict]:
    suffix = doc.path.suffix.lower()
    if suffix == ".docx":
        yield Verdict("UNABLE", "检查程序不能按本条款读取DOCX格式的原件，需人工复核。", None, priority="P1")
        return
    with ExitStack() as opened:
        try:
            book, evidence, limitation = opened.enter_context(table_view(doc, PER_PAGE))
            if suffix == ".pdf" and book is None:
                book, evidence, limitation = opened.enter_context(table_view(doc, STITCHED))
            unread = scanned_pages(doc.path)
        except (FormInputError, OSError, RuntimeError, ValueError) as exc:
            carrier = "PDF" if suffix == ".pdf" else "Excel"
            raise UnreadableOriginal(f"无法读取{carrier}原件，未取得审核结论。", None) from exc
        scope = RuleContext(None, book, combine(), str(doc.path), file_version_id=doc.file_version_id)
        if book is not None:
            scope.bind_workbook(book, doc.file_version_id)
        history = HistoryTables(doc, scope, worksheets(scope) if book is not None else [], evidence, limitation)
        if unread:
            yield history.conclude(unable, f"原件第{'、'.join(map(str, unread))}页为扫描页（没有文字层），检查程序不读取扫描件，需人工复核。")
        else:
            yield history
