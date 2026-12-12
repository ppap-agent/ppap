"""UAES U11: sample stage history, UAES v1.0 (SSH:1, SSH:2).

The original is read as tables (a spreadsheet's cells, a PDF's converted tables); every verdict is decided in code
over the header and row cells it reads. A scanned PDF is not read.
"""

from __future__ import annotations

import re
import unicodedata
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterator

from documents.files.text_rows import scanned_pages
from documents.original import Original
from documents.table.reader import displayed_excel_error

from audit.checker_lib.uaes.diagnostic_sites import native_range_site, native_text_table
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.resources import PER_PAGE, STITCHED
from audit.checker_lib.uaes.resources.sample_history import RESOURCE
from audit.checker_lib.uaes.tables import HOLLOW, cell_text, cited_cell, filled_cells
from audit.clauses import PreparedProof, UnreadableOriginal
from audit.contracts import AuditEvidence, EvidenceSource
from audit.engine.rule_engine import RuleContext, Sheet
from audit.models import ExcelCell
from audit.proofs import ClauseProof, NonEmptyExpect, Undetermined, UnreadGap
from audit.tools.audit_ir import Unread
from audit.tools.compare import compact
from audit.tools.read import FormInputError, evidence_source, table_view, worksheets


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
    end_row: int

    def description(self, carrier: str) -> str:
        return f"{carrier}“{self.sheet.title}”第{self.row}行表头（{'、'.join(text for _, text in self.written)}）"


@dataclass
class DeliveryRecords:
    count: int = 0
    filled: list[Place] = field(default_factory=list)
    blank: list[Place] = field(default_factory=list)
    placeholder: list[Place] = field(default_factory=list)
    future: list[Place] = field(default_factory=list)
    latest: tuple[date, Place] | None = None
    unread: dict[tuple[int, int, str], Unread] = field(default_factory=dict)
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

    def inspected(self, sheet: Sheet, first: int, last: int) -> tuple[EvidenceSource, ...]:
        """A searched native region, not an invented cell for a field with no column. Converted cells are not PDF positions."""
        source = native_range_site(self.doc, sheet.title, first, 1, max(first, last), max(1, sheet.ws.max_column))
        return self._witness(source) if source is not None else ()

    def header_witnesses(self, header: HistoryHeader) -> tuple[EvidenceSource, ...]:
        """The complete set of written labels is the witness; no guessed column for an absent label."""
        return tuple(source for column, value in header.written for source in self.witness(Place.of(value, header.sheet, header.row, column)))

    def witness(self, place: Place) -> tuple[EvidenceSource, ...]:
        if place.cell is None or self.doc.path.suffix.lower() == ".pdf":
            return ()
        sheet, row, column = place.cell
        locator, value = cited_cell(self.scope, sheet.ws, row, column)
        return self._witness(evidence_source(self.doc.file_version_id, locator, " ".join(("" if value is None else str(value)).split())))

    def _witness(self, source: EvidenceSource) -> tuple[EvidenceSource, ...]:
        # Scope sampling in cite() must not evict the actual counterexample.
        if source not in self.citations:
            self.citations.append(source)
        return (source,)

    def named(self, place: Place) -> str:
        if place.cell is not None:
            self.cite(*place.cell)
        return str(place)

    def titled(self, carrier: str) -> bool:
        words = self.scope.resource.sheets[carrier].include_keywords
        return any(_hits(compact(sheet.title), words) or any(_hits(compact(cell_text(cell)), words) for cell in filled_cells(sheet)) for sheet in self.sheets)

    def headers(self, role: str, carrier: str) -> list[HistoryHeader]:
        """Read each titled table independently. A later table cannot complete or replace its header."""
        spec = self.scope.resource.sections[role]
        names = {name: self.scope.resource.columns[name].aliases for name in spec.header_anchors}
        titled = self.scope.resource.sheets[carrier].include_keywords
        headers = []
        for sheet in self.sheets:
            rows: dict[int, list[tuple[int, str]]] = {}
            for cell in filled_cells(sheet):
                rows.setdefault(cell.row_index, []).append((cell.col_index, cell_text(cell)))
            explicit = {row for row, cells in rows.items() if any(_hits(compact(value), titled) for _column, value in cells)}
            starts = sorted(explicit or ({0} if _hits(compact(sheet.title), titled) else set()))
            for start in starts:
                end = next(
                    (row - 1 for row, cells in rows.items() if row > start and (row in explicit or len(cells) == 1 and re.fullmatch(r"[^：:；;。]{1,40}(?:表|清单|台账)", cells[0][1].strip()))),
                    max(rows, default=0),
                )
                for row, cells in rows.items():
                    if not start <= row <= end:
                        continue
                    mapped: dict[str, list[tuple[int, str]]] = {}
                    for column, value in cells:
                        # Headers describe a role; an arbitrary date (e.g. 培训日期) is not a change date.
                        text = compact(value)
                        for name, aliases in names.items():
                            if any(compact(alias) == text or re.fullmatch(re.escape(compact(alias)) + r"(?:简述|描述)", text) for alias in aliases):
                                mapped.setdefault(name, []).append((column, value))
                    if not mapped:
                        continue
                    for column, _ in cells:
                        self.cite(sheet, row, column)
                    headers.append(HistoryHeader(sheet, row, mapped, cells, end))
                    break
                else:
                    # Preserve an explicitly submitted table even if none of its fields are recognizable.
                    headers.append(HistoryHeader(sheet, start or 1, {}, rows.get(start, []), end))
        return headers

    def records(self, header: HistoryHeader, *, date_field: str, count_field: str, text_field: str, batch_field: str, required: NonEmptyExpect, today: date) -> DeliveryRecords:
        """Read only delivery records, ending at a signature block or an uncertain boundary."""
        sheet, mapped = header.sheet, header.columns
        records = DeliveryRecords()
        original = native_text_table(self.doc, sheet.title)
        for index in range(header.row + 1, header.end_row + 1):
            sign_off = self.sign_off_row(sheet, index, mapped, date_field=date_field, count_field=count_field, text_field=text_field)
            if sign_off is not False:
                if sign_off is None:
                    records.unclear_boundary = index
                break
            entries: list[tuple[str, int, Any, EvidenceSource | None]] = []
            for name, columns in mapped.items():
                for column, _label in columns:
                    native = original.cell(index, column) if original else None
                    if native is None or native["state"] == "known":
                        entries.append((name, column, sheet.cell(index, column).value(), None))
                    else:
                        locator = ExcelCell(sheet=sheet.title, cell=native["anchor"])
                        error = displayed_excel_error(native)
                        if error and error in required.blank_tokens:
                            entries.append((name, column, error, EvidenceSource(file_version_id=self.doc.file_version_id, kind="structure", locator=locator, excerpt=error)))
                        else:
                            records.unread[index, column, name] = Unread("原件单元格没有可核对的值", EvidenceSource(file_version_id=self.doc.file_version_id, kind="structure", locator=locator))
            # A row with only its batch number and every other column empty is not a record (SSH:2).
            if not any(name != batch_field and self.scope.ops.is_filled(value) for name, _column, value, _source in entries):
                continue
            records.count += 1
            for name, column, value, source in entries:
                if source is None:
                    self.cite(sheet, index, column)
                text = unicodedata.normalize("NFKC", "" if value is None else str(value)).strip()
                if not text or text in HOLLOW:
                    records.blank.append(Place.of(f"第{index}行{name}", sheet, index, column))
                elif required.is_violated_by(text):
                    place = Place.of(f"第{index}行{name}“{text}”", sheet, index, column)
                    place.source = source
                    records.placeholder.append(place)
                else:
                    records.filled.append(Place.of(text, sheet, index, column))
                    if name != date_field:
                        continue
                    day = sample_date(value)
                    if day is None:
                        witnesses = self.witness(Place.of(str(value), sheet, index, column))
                        records.unread[index, column, name] = Unread(f"“{value}”未能读为日期", next(iter(witnesses), None))
                        continue
                    if day > today:
                        records.future.append(Place.of(f"第{index}行{name}{day.isoformat()}晚于审核基准日（审核当天）{today.isoformat()}", sheet, index, column))
                    if records.latest is None or day > records.latest[0]:
                        records.latest = (day, Place.of(f"第{index}行{name}{day.isoformat()}", sheet, index, column))
        return records

    def own_date(self, header: HistoryHeader) -> tuple[date, Place] | None:
        """The form's own date: a cell labelled 编制/填表/制表/文件日期, or a bare 日期 above the header row."""
        sheet = header.sheet
        found: dict[date, Place] = {}
        for cell in filled_cells(sheet):
            if cell.row_index == header.row:
                continue
            text = unicodedata.normalize("NFKC", cell_text(cell)).strip()
            label = re.fullmatch(r"(?P<label>编制日期|填表日期|制表日期|文件日期|日期|date)\s*[:：]?\s*(?P<value>.*)", text, re.I | re.S)
            if not label or compact(label["label"]) in {"日期", "date"} and cell.row_index > header.row:
                continue
            value: Any = label["value"].strip()
            column = cell.col_index
            if not value:
                beside = [other for other in filled_cells(sheet, row_min=cell.row_index, row_max=cell.row_index) if other.col_index > cell.col_index]
                if not beside:
                    continue
                value, column = beside[0].value(), beside[0].col_index
            day = sample_date(value)
            if day is not None:
                found[day] = Place.of(f"第{cell.row_index}行文件日期{day.isoformat()}", sheet, cell.row_index, column)
        return next(iter(found.items())) if len(found) == 1 else None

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


# "作成"/"作成者"/"Made by" sign as the preparer (product owner, 2026-12-04).
_SIGNER = re.compile(r"(?P<role>编制|校对|审核|批准|作成|prepared|checked|approved|made(?=by))(?P<qualifier>人|者|by)?(?:[:;](?P<value>.+))?")


@contextmanager
def read_history(doc: Original, label: str) -> Iterator[HistoryTables | PreparedProof]:
    def unavailable(point_id: str, reason: str, evidence: AuditEvidence | None = None) -> PreparedProof:
        gap = UnreadGap(point_id=point_id, scope_label=label, reason=reason, sources=evidence.sources if evidence else ())
        return PreparedProof(ClauseProof(outcomes=(Undetermined(gap=gap),)), evidence=evidence, priority="P1")

    suffix = doc.path.suffix.lower()
    if suffix == ".docx":
        yield unavailable("docx-unsupported", "检查程序不能按本条款读取DOCX格式的原件，需人工复核。")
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
        scope = RuleContext(None, book, RESOURCE, str(doc.path), file_version_id=doc.file_version_id)
        if book is not None:
            scope.bind_workbook(book, doc.file_version_id)
        history = HistoryTables(doc, scope, worksheets(scope) if book is not None else [], evidence, limitation)
        if unread:
            yield unavailable("history-read", f"原件第{'、'.join(map(str, unread))}页为扫描页（没有文字层），检查程序不读取扫描件，需人工复核。", evidence)
        else:
            yield history
