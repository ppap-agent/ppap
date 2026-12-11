"""Multi-carrier workbook opening, coordinate translation, and ProofChecker-safe proof builders.

Connects ``Original`` (``.xlsx``, ``.xls``, ``.xlsm``, ``.pdf``, ``.docx``) to the four declarative layout
extractors in ``audit.tools.layout_extractors`` without mutable agent classes or global resources.
Every ``EvidenceSource`` returned through ``CarrierWorkbook`` is verified against ``doc.snapshot`` so downstream
``ProofChecker.verify_clause_proof`` always sees authentic original coordinates and verbatim excerpts.
"""

from __future__ import annotations

import hashlib
import inspect
import io
import os
import re
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, TypeVar

from documents.contracts import ConversionArtifact, FileRef
from documents.excel import ExcelLoader, load_excel_workbook
from documents.original import Original
from documents.table.address import ref
from documents.word import (
    WordDocument,
    WordImageEvidence,
    WordParagraphBlock,
    WordTableBlock,
    extract_docx_structure,
    resolve_docx_image_evidence,
    word_document_to_workbook,
)
from openpyxl import Workbook, load_workbook
from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_core import _contains_excerpt
from audit.clauses import PreparedProof, UnreadableOriginal, quote_clause
from audit.contracts import AuditEvidence, AuditInput, EvidenceDiagnostic, EvidenceSource, GroupContextInput
from audit.engine.runtime import get_runtime
from audit.evidence import resolve
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell, ExcelRange, FileSpan, Locator, PdfPage, WordCell, WordParagraph
from audit.proofs import (
    ClauseProof,
    ConflictDefect,
    EqualsExpect,
    InBoundsExpect,
    InSetExpect,
    MergeScope,
    Met,
    NonEmptyExpect,
    NotApplicable,
    PointOutcome,
    ReadScope,
    RuleGap,
    ScopeDefect,
    SupplyDefect,
    TargetDefect,
    Undetermined,
    UnreadGap,
    Violated,
)
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.compare import compact
from audit.tools.layout_extractors import (
    ColumnBindSpec,
    DetailRow,
    FieldBindSpec,
    bind_fields,
    observe_checkbox,
    scan_detail_rows,
    select_sheets,
)
from audit.tools.visual import VisualReading

_T = TypeVar("_T")

STANDARD_TABLE_FORMATS: frozenset[str] = frozenset({".xlsx", ".xls", ".xlsm", ".pdf"})
DOCX_TABLE_FORMATS: frozenset[str] = frozenset({".xlsx", ".xls", ".xlsm", ".pdf", ".docx"})

_UNCONFIRMED_PDF_CODES = frozenset(
    {
        "native_table_unconfirmed",
        "native_visual_evidence_required",
        "ocr_evidence_unconfigured",
        "ocr_page_selection_required",
        "ocr_table_unconfirmed",
        "ocr_cell_unconfirmed",
    }
)


@dataclass(frozen=True, slots=True)
class DocxTableContract:
    """Declarative recognition contract for one primary DOCX business table."""

    title: str
    anchors: tuple[str, ...]
    minimum_anchor_hits: int = 2
    placeholder_markers: tuple[str, ...] = ()
    named_tables: tuple[tuple[str, tuple[str, ...], int], ...] = ()
    scoring_headers: tuple[tuple[str, ...], ...] = ()


EQUIPMENT_DOCX_CONTRACT = DocxTableContract(
    title="设备验收清单",
    anchors=("产线/工序", "设备开发", "设备验收", "设备", "验收结果"),
    scoring_headers=(
        ("设备名称", "设备"),
        ("设备供应商", "供应商", "厂家", "制造商"),
        ("设备编号", "资产编号"),
        ("产线/工序", "工序", "工位"),
        ("数量", "台数"),
        ("验收结果", "状态", "结论"),
    ),
)

PSW_DOCX_CONTRACT = DocxTableContract(
    title="PSW主表",
    anchors=("零件提交保证书", "重量", "供应商名称/供应商代码", "提交原因", "认可情况"),
    placeholder_markers=("xxxx", "填写禁用物质报告编号", "sample", "示例"),
    named_tables=(("尺寸/材料/性能结果附表", ("尺寸结果", "材料试验", "性能试验"), 2),),
    scoring_headers=(
        ("零件名称",),
        ("零件号", "顾客零件号"),
        ("重量",),
        ("供应商名称", "制造厂名称"),
        ("提交等级",),
        ("认可情况", "处置"),
    ),
)


@dataclass(frozen=True, slots=True)
class CarrierOpenIssue:
    """Non-throwing business or observation issue encountered while preparing a carrier workbook."""

    kind: Literal["unable", "missing_table", "ambiguous_table"]
    reason: str
    artifact: ConversionArtifact | None = None


def _norm_docx_text(value: object) -> str:
    return "".join(str(value).split()).lower()


def _sheet_all_text(sheet: Worksheet) -> str:
    return _norm_docx_text("\n".join(str(cell.value) for row in sheet.iter_rows() for cell in row if cell.value is not None))


def _score_docx_sheet(sheet: Worksheet, contract: DocxTableContract) -> tuple[int, int, int, int]:
    header_hits = 0
    header_end_row = sheet.max_row + 1
    if contract.scoring_headers:
        max_scan = min(sheet.max_row or 1, 20)
        matched_roles: dict[int, int] = {}
        for row_idx in range(1, max_scan + 1):
            for col_idx in range(1, (sheet.max_column or 1) + 1):
                val = sheet.cell(row_idx, col_idx).value
                key = compact(val)
                if not key:
                    continue
                for role_idx, aliases in enumerate(contract.scoring_headers):
                    if role_idx not in matched_roles and any(compact(alias) in key for alias in aliases if compact(alias)):
                        matched_roles[role_idx] = row_idx + 1
        header_hits = len(matched_roles)
        if matched_roles:
            header_end_row = min(matched_roles.values())
    data_cells = 0
    if header_end_row <= (sheet.max_row or 0):
        data_cells = sum(1 for row in sheet.iter_rows(min_row=header_end_row) for cell in row if cell.value is not None and bool(str(cell.value).strip()))
    text = _sheet_all_text(sheet)
    anchor_hits = sum(_norm_docx_text(anchor) in text for anchor in contract.anchors)
    placeholder_hits = sum(text.count(_norm_docx_text(marker)) for marker in contract.placeholder_markers)
    return header_hits, data_cells, anchor_hits, -placeholder_hits


class _DocxLocatorMap:
    """Maps worksheet cell coordinates back to 1-based WordCell / WordParagraph original locators."""

    def __init__(self, document: WordDocument, workbook: Workbook, images: tuple[WordImageEvidence, ...]) -> None:
        tables = [block for block in document.blocks if isinstance(block, WordTableBlock)]
        self._table_by_sheet = {id(sheet): table for sheet, table in zip(workbook.worksheets, tables, strict=False)}
        self.document = document
        self.images = images

    def _cell_position(self, ws: Worksheet, source_path: str) -> tuple[int, int] | None:
        table = self._table_by_sheet.get(id(ws))
        if table is None:
            return None
        matching = [cell for cell in table.cells if cell.origin and source_path.startswith(cell.source.path)]
        if not matching:
            return None
        chosen = max(matching, key=lambda item: len(item.source.path))
        return chosen.row + 1, chosen.col + 1

    def source_locator(self, part: str, path: str) -> Locator | None:
        if part != "word/document.xml":
            return None
        for block in self.document.blocks:
            if block.source.part != part:
                continue
            if isinstance(block, WordTableBlock):
                hit = re.fullmatch(r"body/tbl\[(\d+)\]", block.source.path)
                if hit is None:
                    continue
                for cell in block.cells:
                    if cell.origin and (path == cell.source.path or path.startswith(cell.source.path + "/")):
                        return WordCell(table=int(hit[1]), row=cell.row + 1, column=cell.col + 1)
            elif isinstance(block, WordParagraphBlock):
                hit = re.fullmatch(r"body/p\[(\d+)\]", block.source.path)
                if hit is not None and (path == block.source.path or path.startswith(block.source.path + "/")):
                    return WordParagraph(paragraph=int(hit[1]))
        return None

    def cell_locator(self, ws: Worksheet, row: int, column: int) -> Locator | None:
        table = self._table_by_sheet.get(id(ws))
        if table is None:
            return None
        for cell in table.cells:
            if cell.origin and cell.row <= row - 1 < cell.row + cell.rowspan and cell.col <= column - 1 < cell.col + cell.colspan:
                return self.source_locator(cell.source.part, cell.source.path)
        return None

    def checkbox_controls(self, ws: Worksheet) -> list[tuple[int, int, bool]]:
        controls: list[tuple[int, int, bool]] = []
        for item in self.document.visual_evidence:
            if item.kind not in {"checkbox_character", "content_control"} or item.checked is None:
                continue
            pos = self._cell_position(ws, item.source.path)
            if pos is not None:
                controls.append((*pos, item.checked))
        return sorted(controls, key=lambda entry: (entry[0], entry[1], not entry[2]))

    def sheet_images(self, ws: Worksheet | None = None) -> tuple[WordImageEvidence, ...]:
        if ws is None:
            return self.images
        return tuple(img for img in self.images if self._cell_position(ws, img.evidence.source.path) is not None)


def _coord_to_row_col(address: str) -> tuple[int, int]:
    from openpyxl.utils.cell import coordinate_to_tuple

    return coordinate_to_tuple(address)


@dataclass
class CarrierWorkbook:
    """A prepared openpyxl Workbook paired with its frozen Original and ProofChecker-safe coordinate translator."""

    doc: Original
    workbook: Workbook | None
    source_format: str
    issue: CarrierOpenIssue | None = None
    conversion_artifact: ConversionArtifact | None = None
    docx_map: _DocxLocatorMap | None = None
    _formula_book: Workbook | None = field(default=None, init=False, repr=False)
    _owned_books: list[Workbook] = field(default_factory=list, init=False, repr=False)

    @property
    def file_version_id(self) -> str:
        return self.doc.file_version_id

    def close(self) -> None:
        if self._formula_book is not None:
            try:
                self._formula_book.close()
            except Exception:
                pass
            self._formula_book = None
        for book in self._owned_books:
            try:
                book.close()
            except Exception:
                pass
        self._owned_books.clear()

    def uncomputed(self, sheet: Worksheet, row: int, col: int) -> bool:
        if self.source_format not in {"xlsx", "xlsm"}:
            return False
        if self._formula_book is None:
            try:
                self._formula_book = load_workbook(str(self.doc.path), data_only=False)
            except Exception:
                return False
        if sheet.title not in self._formula_book.sheetnames:
            return False
        raw_cell = self._formula_book[sheet.title].cell(row, col)
        return getattr(raw_cell, "data_type", None) == "f"

    def page_texts(self) -> tuple[str, ...]:
        if self.source_format != "pdf":
            return ()
        pages = self.doc.snapshot.get("pages") or ()
        return tuple(str(page.get("text") or "") for page in pages if isinstance(page, Mapping))

    def fallback_source(self) -> EvidenceSource:
        snap = self.doc.snapshot
        if self.source_format in {"xlsx", "xlsm", "xls"}:
            tables = snap.get("tables") or ()
            if tables:
                sheet_name = str(tables[0]["id"])
                loc = ExcelCell(sheet=sheet_name, cell="A1")
                try:
                    obs = resolve(snap, loc)
                except ValueError:
                    obs = None
                if obs is not None and obs.known:
                    return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=loc, excerpt="\n".join(obs.values)[:500])
        elif self.source_format == "pdf":
            pages = snap.get("pages") or ()
            if pages:
                first_text = str(pages[0].get("text") or "").strip()
                if first_text:
                    line = first_text.splitlines()[0].strip()[:200]
                    return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=PdfPage(page=1), excerpt=line)
        elif self.source_format == "docx":
            return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=FileSpan(part="word/document.xml"))
        return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=FileSpan())

    @staticmethod
    def _match_interleaved_pdf_prose(raw_excerpt: str, page_text: str, page_loc: PdfPage) -> str | None:
        if "\n" not in raw_excerpt or len(raw_excerpt) < 24 or not re.search(r"[\u4e00-\u9fff]", raw_excerpt):
            return None
        spans = [(m.start(), m.end(), m.group(0)) for m in re.finditer(r"\S+", raw_excerpt)]
        if len(spans) < 2 or len(spans) > 80:
            return None
        total_chars = sum(len(token) for _, _, token in spans)
        matched_chars = sum(len(token) for _, _, token in spans if _contains_excerpt(token, page_text, page_loc))
        if total_chars == 0 or matched_chars / total_chars < 0.85:
            return None
        best = ""
        best_compact_len = 0
        count = len(spans)
        for start_idx in range(count):
            for end_idx in range(count - 1, start_idx - 1, -1):
                candidate = raw_excerpt[spans[start_idx][0] : spans[end_idx][1]]
                compact_len = len(re.sub(r"\s+", "", candidate))
                if compact_len <= best_compact_len or compact_len < 8:
                    break
                if re.search(r"[\u4e00-\u9fff]", candidate) and _contains_excerpt(candidate, page_text, page_loc):
                    best = candidate
                    best_compact_len = compact_len
                    break
        return best or None

    @staticmethod
    def _pdf_excerpt_candidates(raw_excerpt: str) -> list[str]:
        candidates = [raw_excerpt]
        if hit := re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})(?:\s+00:00:00)?", raw_excerpt):
            y, mm, dd = hit.groups()
            m_int, d_int = int(mm), int(dd)
            for alt in (f"{y}-{mm}-{dd}", f"{y}/{mm}/{dd}", f"{y}.{mm}.{dd}", f"{y}-{m_int}-{d_int}", f"{y}/{m_int}/{d_int}", f"{y}.{m_int}.{d_int}", f"{y}年{m_int}月{d_int}日", f"{y}年{mm}月{dd}日"):
                if alt not in candidates:
                    candidates.append(alt)
        elif re.fullmatch(r"[+-]?\d+(?:\.\d+)?", raw_excerpt):
            try:
                dec = Decimal(raw_excerpt)
            except Exception:
                dec = None
            if dec is not None and dec.is_finite():
                if dec == dec.to_integral_value() and abs(dec) >= 1000:
                    candidates.append(f"{int(dec):,}")
                if Decimal(0) < abs(dec) <= Decimal(1):
                    pct = format((dec * 100).normalize(), "f")
                    candidates.append(f"{pct}%")
        return candidates

    def try_translate_source(self, source: EvidenceSource) -> EvidenceSource | None:
        if source.file_version_id != self.file_version_id or source.kind != "structure":
            return source
        loc = source.locator
        snap = self.doc.snapshot

        if self.source_format in {"xlsx", "xlsm", "xls"}:
            tables = {str(t["id"]): t for t in snap.get("tables", ())}
            table = tables.get(loc.sheet) if isinstance(loc, (ExcelCell, ExcelRange)) else None
            if isinstance(loc, ExcelRange):
                if table is None:
                    return None
                max_r, max_c = max(1, int(table["rows"])), max(1, int(table["cols"]))
                r1, c1 = _coord_to_row_col(loc.start)
                r2, c2 = _coord_to_row_col(loc.end)
                cr2, cc2 = min(max(1, r2), max_r), min(max(1, c2), max_c)
                cr1, cc1 = min(max(1, r1), cr2), min(max(1, c1), cc2)
                clamped = ExcelRange(sheet=loc.sheet, start=ref(cr1, cc1), end=ref(cr2, cc2))
                if (cr2 - cr1 + 1) * (cc2 - cc1 + 1) <= 4096:
                    try:
                        range_obs = resolve(snap, clamped)
                    except ValueError:
                        range_obs = None
                    if range_obs is None or not range_obs.known:
                        start_cell = ExcelCell(sheet=loc.sheet, cell=clamped.start)
                        try:
                            head = resolve(snap, start_cell)
                        except ValueError:
                            head = None
                        if head is not None and head.known:
                            return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=start_cell, excerpt="\n".join(head.values)[:500])
                        return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=FileSpan())
                return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=clamped, excerpt="")
            if isinstance(loc, ExcelCell):
                if table is None:
                    return None
                try:
                    obs = resolve(snap, loc)
                except ValueError:
                    obs = None
                if obs is not None and obs.known:
                    return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=loc, excerpt="\n".join(obs.values)[:500])
                max_r, max_c = max(1, int(table["rows"])), max(1, int(table["cols"]))
                r, c = _coord_to_row_col(loc.cell)
                has_sheet_visual = any(v.get("placement") == "sheet" for v in table.get("visual_evidence", ()))
                if obs is None and (r > table["rows"] or c > table["cols"]) and r <= max_r + 1 and c <= max_c + 1 and not has_sheet_visual and not source.excerpt.strip():
                    return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=loc, excerpt="")
                return None
            if isinstance(loc, FileSpan):
                return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=loc, excerpt="")
            return source

        if self.source_format == "docx":
            if self.workbook is not None and self.docx_map is not None and isinstance(loc, (ExcelCell, ExcelRange)):
                ws = self.workbook[loc.sheet] if loc.sheet in self.workbook.sheetnames else None
                if ws is not None:
                    r, c = _coord_to_row_col(loc.cell if isinstance(loc, ExcelCell) else loc.start)
                    mapped = self.docx_map.cell_locator(ws, r, c)
                    if mapped is not None:
                        try:
                            obs = resolve(snap, mapped)
                        except ValueError:
                            obs = None
                        if obs is not None and obs.known:
                            excerpt = "" if isinstance(loc, ExcelRange) else "\n".join(obs.values)[:500]
                            return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=mapped, excerpt=excerpt)
            if isinstance(loc, (WordCell, WordParagraph)):
                try:
                    obs = resolve(snap, loc)
                except ValueError:
                    obs = None
                if obs is not None and obs.known:
                    return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=loc, excerpt="\n".join(obs.values)[:500])
            if isinstance(loc, (ExcelRange, FileSpan)) and not source.excerpt.strip():
                return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=FileSpan(part="word/document.xml"))
            return None

        if self.source_format == "pdf":
            pages = snap.get("pages") or ()
            raw_excerpt = source.excerpt.strip()
            if (isinstance(loc, ExcelRange) and not raw_excerpt) or not raw_excerpt:
                for idx, page in enumerate(pages, 1):
                    if str(page.get("text") or "").strip():
                        return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=PdfPage(page=idx), excerpt="")
                return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=FileSpan())
            candidates = self._pdf_excerpt_candidates(raw_excerpt)
            for idx, page in enumerate(pages, 1):
                page_text = str(page.get("text") or "")
                page_loc = PdfPage(page=idx)
                for candidate in candidates:
                    if candidate and _contains_excerpt(candidate, page_text, page_loc):
                        return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=page_loc, excerpt=candidate[:500])
                if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", raw_excerpt):
                    try:
                        expected_dec = Decimal(raw_excerpt)
                    except Exception:
                        expected_dec = None
                    if expected_dec is not None:
                        for token in re.findall(r"[+-]?\d[\d,]*(?:\.\d+)?", page_text):
                            try:
                                if Decimal(token.replace(",", "")) == expected_dec and _contains_excerpt(token, page_text, page_loc):
                                    return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=page_loc, excerpt=token[:500])
                            except Exception:
                                continue
                if prose_excerpt := self._match_interleaved_pdf_prose(raw_excerpt, page_text, page_loc):
                    return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=page_loc, excerpt=prose_excerpt[:500])
            return None

        return None

    def translate_source(self, source: EvidenceSource) -> EvidenceSource:
        if source.file_version_id != self.file_version_id or source.kind != "structure":
            return source
        matched = self.try_translate_source(source)
        return matched if matched is not None else self.fallback_source()

    def translate_scope(self, scope: ReadScope) -> ReadScope:
        unread = tuple(gap.model_copy(update={"sources": tuple(dict.fromkeys(self.translate_source(s) for s in gap.sources))}) for gap in scope.unread)
        searched = tuple(dict.fromkeys(self.translate_source(s) for s in scope.searched_sources))
        return scope.model_copy(update={"unread": unread, "searched_sources": searched})

    def translate_fact(self, fact: RawFact[_T]) -> RawFact[_T]:
        if isinstance(fact, Read):
            if self.source_format in {"pdf", "docx"} and fact.raw is not None and str(fact.raw).strip():
                matched = self.try_translate_source(fact.source)
                if matched is None:
                    return Unread("转换单元格内容未能在原件定位核实，需人工复核", self.fallback_source())
                label = self.translate_source(fact.label_source) if fact.label_source is not None else None
                return Read(fact.raw, matched, label)
            label = self.translate_source(fact.label_source) if fact.label_source is not None else None
            return Read(fact.raw, self.translate_source(fact.source), label)
        if isinstance(fact, Unread):
            src = self.translate_source(fact.source) if fact.source is not None else None
            return Unread(fact.reason, src)
        return MissingSlot(self.translate_scope(fact.searched))

    def select_sheets(
        self,
        *,
        include: Sequence[str] = (),
        exclude: Sequence[str] = (),
        content_anchors: Sequence[str] = (),
        fallback_all: bool = False,
        max_anchor_rows: int = 30,
        max_anchor_cols: int = 20,
        empty_basis: str | None = None,
    ) -> tuple[tuple[Worksheet, ...], ReadScope]:
        assert self.workbook is not None
        sheets, scope = select_sheets(
            self.workbook,
            file_version_id=self.file_version_id,
            include=include,
            exclude=exclude,
            content_anchors=content_anchors,
            fallback_all=fallback_all,
            max_anchor_rows=max_anchor_rows,
            max_anchor_cols=max_anchor_cols,
            empty_basis=empty_basis,
        )
        return sheets, self.translate_scope(scope)

    def bind_fields(
        self,
        sheet: Worksheet,
        specs: Mapping[str, FieldBindSpec],
        *,
        max_rows: int = 60,
        max_cols: int = 30,
    ) -> tuple[dict[str, RawFact[Any]], ReadScope]:
        facts, scope = bind_fields(
            sheet,
            specs,
            file_version_id=self.file_version_id,
            max_rows=max_rows,
            max_cols=max_cols,
            uncomputed=self.uncomputed,
        )
        translated_facts = {role: self.translate_fact(fact) for role, fact in facts.items()}
        translated_scope = self.translate_scope(scope)
        degraded = [
            UnreadGap(
                point_id=f"{sheet.title}!{role}",
                scope_label=f"字段“{role}”",
                reason=new_fact.reason,
                sources=(new_fact.source,) if new_fact.source is not None else (),
            )
            for role, old_fact in facts.items()
            if isinstance(old_fact, Read) and isinstance((new_fact := translated_facts[role]), Unread)
        ]
        if degraded:
            translated_scope = translated_scope.model_copy(update={"checked": max(0, translated_scope.checked - len(degraded)), "unread": (*translated_scope.unread, *degraded)})
        return translated_facts, translated_scope

    def scan_detail_rows(
        self,
        sheet: Worksheet,
        *,
        columns: Mapping[str, ColumnBindSpec],
        required_columns: Collection[str] = (),
        header_max_row: int = 40,
        header_band: int = 1,
        max_cols: int = 60,
        max_rows: int = 5000,
        inherit_merged: Collection[str] = (),
        anchor_columns: Collection[str] = (),
        row_filter: Callable[[Mapping[str, RawFact[Any]]], bool] | None = None,
        skip_pattern: Callable[[Mapping[str, RawFact[Any]]], bool] | None = None,
        stop_tokens: Collection[str] = (),
        empty_basis: str | None = None,
    ) -> tuple[tuple[DetailRow, ...], dict[str, EvidenceSource], ReadScope]:
        rows, headers, scope = scan_detail_rows(
            sheet,
            file_version_id=self.file_version_id,
            columns=columns,
            required_columns=required_columns,
            header_max_row=header_max_row,
            header_band=header_band,
            max_cols=max_cols,
            max_rows=max_rows,
            inherit_merged=inherit_merged,
            anchor_columns=anchor_columns,
            row_filter=row_filter,
            skip_pattern=skip_pattern,
            stop_tokens=stop_tokens,
            empty_basis=empty_basis,
            uncomputed=self.uncomputed,
        )
        translated_rows_list: list[DetailRow] = []
        row_gaps: list[UnreadGap] = []
        for row in rows:
            had_unread = any(isinstance(fact, Unread) for fact in row.fields.values())
            new_fields = {role: self.translate_fact(fact) for role, fact in row.fields.items()}
            new_unreads = [fact for fact in new_fields.values() if isinstance(fact, Unread)]
            if not had_unread and new_unreads:
                row_gaps.append(
                    UnreadGap(
                        point_id=f"{sheet.title}!R{row.row_index}",
                        scope_label=f"第{row.row_index}行",
                        reason="；".join(dict.fromkeys(fact.reason for fact in new_unreads)),
                        sources=tuple(dict.fromkeys(fact.source for fact in new_unreads if fact.source is not None)),
                    )
                )
            translated_rows_list.append(
                DetailRow(
                    row.row_index,
                    new_fields,
                    {role: (unit, self.translate_source(src)) for role, (unit, src) in row.units.items()},
                )
            )
        translated_headers = {role: self.translate_source(src) for role, src in headers.items()}
        translated_scope = self.translate_scope(scope)
        if row_gaps:
            translated_scope = translated_scope.model_copy(update={"checked": max(0, translated_scope.checked - len(row_gaps)), "unread": (*translated_scope.unread, *row_gaps)})
        return tuple(translated_rows_list), translated_headers, translated_scope

    def observe_checkbox(
        self,
        options: Sequence[str],
        *,
        cell_texts: Sequence[tuple[str, EvidenceSource]] = (),
        visual_reading: VisualReading | None = None,
        visual_field_map: Mapping[str, str] | None = None,
    ) -> tuple[dict[str, RawFact[bool]], ReadScope]:
        translated_cells = tuple((text, self.translate_source(src)) for text, src in cell_texts)
        facts, scope = observe_checkbox(
            options,
            file_version_id=self.file_version_id,
            cell_texts=translated_cells,
            visual_reading=visual_reading,
            visual_field_map=visual_field_map or {},
        )
        return {opt: self.translate_fact(fact) for opt, fact in facts.items()}, self.translate_scope(scope)

    def prepared_evidence(self, proof: ClauseProof, *, extra_diagnostics: Sequence[EvidenceDiagnostic] = ()) -> AuditEvidence | None:
        sources = proof.cited_sources()
        kinds = {s.kind for s in sources}
        used: Literal["none", "structure", "visual", "both"] = "both" if len(kinds) == 2 else next(iter(kinds), "none")
        if self.source_format == "pdf" and self.conversion_artifact is not None:
            observed = self.conversion_artifact.diagnostics or {}
            strategies: list[str] = []
            for attempt in observed.get("conversion_attempts") or []:
                if isinstance(attempt, Mapping) and attempt.get("backend"):
                    strategies.append(str(attempt["backend"]))
            if self.conversion_artifact.strategy_used and self.conversion_artifact.strategy_used not in strategies:
                strategies.append(self.conversion_artifact.strategy_used)
            return AuditEvidence(
                required="structure_or_visual",
                used=used,
                source_format="pdf",
                prepared_format="xlsx" if self.conversion_artifact.success else "pdf",
                conversion_strategies=tuple(strategies),
                sources=sources,
                diagnostics=tuple(extra_diagnostics),
            )
        if extra_diagnostics:
            fmt: Any = self.source_format if self.source_format in {"xlsx", "xls", "xlsm", "pdf", "docx", "doc"} else "xlsx"
            return AuditEvidence(
                required="structure_or_visual",
                used=used,
                source_format=fmt,
                prepared_format="docx" if fmt == "doc" else fmt,
                sources=sources,
                diagnostics=tuple(extra_diagnostics),
            )
        return None


def _convert_pdf_file(path: Path, *, doc_type: PpapDocumentType | None = None) -> ConversionArtifact:
    from documents.conversion import pipeline as conversion_pipeline

    file_ref = FileRef(location=str(path))
    runtime = get_runtime()
    if runtime is not None:
        try:
            params = inspect.signature(runtime.convert_pdf_to_excel).parameters
            if "doc_type" in params:
                return runtime.convert_pdf_to_excel(file_ref, enable_cache=True, doc_type=doc_type)
            return runtime.convert_pdf_to_excel(file_ref, enable_cache=True)
        except Exception as exc:
            if type(exc).__name__ == "ReadAbort" and getattr(exc, "status", "") == "UNABLE":
                return ConversionArtifact(success=False, diagnostics={"error_code": "ocr_evidence_unconfigured", "error": str(exc)})
            raise
    fn = conversion_pipeline.convert_pdf_to_excel_auto
    params = inspect.signature(fn).parameters
    if "doc_type" in params:
        return fn(file_ref, enable_cache=True, doc_type=doc_type)
    return fn(file_ref, enable_cache=True)


def _cleanup_conversion_temps(artifact: ConversionArtifact) -> None:
    candidates = list(artifact.temp_files or ())
    if artifact.xlsx_path and artifact.xlsx_path not in candidates:
        candidates.append(artifact.xlsx_path)
    for temp_path in candidates:
        try:
            if temp_path and os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass


@contextmanager
def open_carrier_workbook(
    doc: Original,
    *,
    doc_type: PpapDocumentType | None = None,
    docx_contract: DocxTableContract | None = None,
) -> Iterator[CarrierWorkbook]:
    """Open an Original (Excel, PDF, or DOCX) as a CarrierWorkbook and clean up temporary resources on exit."""
    suffix = doc.path.suffix.lower().lstrip(".")
    carrier: CarrierWorkbook | None = None
    try:
        if suffix in {"xlsx", "xls", "xlsm"}:
            runtime = get_runtime()
            owned = False
            try:
                if runtime is not None:
                    wb = runtime.load_workbook_auto(FileRef(location=str(doc.path)))
                else:
                    wb = load_excel_workbook(str(doc.path))
                    owned = True
            except Exception as exc:
                raise UnreadableOriginal("原件读取失败，尚未取得业务结论。", None) from exc
            if not isinstance(wb, Workbook):
                raise UnreadableOriginal("原件不是有效的工作簿。", None)
            carrier = CarrierWorkbook(doc=doc, workbook=wb, source_format=suffix)
            if owned:
                carrier._owned_books.append(wb)
            yield carrier
            return

        if suffix == "pdf":
            cache_key = ("carrier_pdf_conversion", str(doc_type))
            receipt_key = ("carrier_pdf_conversion_receipt", str(doc_type))
            cached_bytes = doc.read_cache.get(cache_key)
            cached_receipt = doc.read_cache.get(receipt_key)
            if cached_bytes is not None and cached_receipt is not None:
                cached_artifact = ConversionArtifact.model_validate_json(cached_receipt)
                stream = io.BytesIO(cached_bytes)
                wb = ExcelLoader.load_workbook(stream)
                setattr(wb, "_ppap_source_bytes", cached_bytes)
                carrier = CarrierWorkbook(doc=doc, workbook=wb, source_format="pdf", conversion_artifact=cached_artifact)
                carrier._owned_books.append(wb)
                yield carrier
                return

            runtime_owns_temps = hasattr(get_runtime(), "_closeables")
            try:
                artifact = _convert_pdf_file(doc.path, doc_type=doc_type)
            except Exception as exc:
                raise UnreadableOriginal("PDF 转换失败，尚未取得业务结论。", None) from exc
            if not artifact.success or not artifact.xlsx_path:
                code = str((artifact.diagnostics or {}).get("error_code") or "")
                if not runtime_owns_temps:
                    _cleanup_conversion_temps(artifact)
                if code in _UNCONFIRMED_PDF_CODES:
                    carrier = CarrierWorkbook(
                        doc=doc,
                        workbook=None,
                        source_format="pdf",
                        issue=CarrierOpenIssue(kind="unable", reason="当前原件未取得可确认的表格证据，需核对原件。", artifact=artifact),
                        conversion_artifact=artifact,
                    )
                    yield carrier
                    return
                raise UnreadableOriginal("PDF to Excel conversion failed, cannot run deterministic rule checker.", None)
            try:
                xlsx_bytes = Path(artifact.xlsx_path).read_bytes()
                wb = load_excel_workbook(artifact.xlsx_path)
            except Exception as exc:
                if not runtime_owns_temps:
                    _cleanup_conversion_temps(artifact)
                raise UnreadableOriginal("转换后的工作簿无法读取，尚未取得业务结论。", None) from exc
            if not runtime_owns_temps:
                _cleanup_conversion_temps(artifact)
            sanitized_artifact = artifact.model_copy(update={"xlsx_path": None, "temp_files": []})
            doc.read_cache[cache_key] = xlsx_bytes
            doc.read_cache[receipt_key] = sanitized_artifact.model_dump_json().encode()
            carrier = CarrierWorkbook(doc=doc, workbook=wb, source_format="pdf", conversion_artifact=sanitized_artifact)
            carrier._owned_books.append(wb)
            yield carrier
            return

        if suffix == "docx":
            try:
                content = doc.content
            except Exception as exc:
                raise UnreadableOriginal("DOCX 原件读取失败，尚未取得业务结论。", None) from exc
            word_doc = extract_docx_structure(content)
            if not word_doc.valid:
                detail = "; ".join(item.message for item in word_doc.diagnostics) or "无法解析 DOCX 结构"
                raise UnreadableOriginal(f"DOCX 解析失败: {detail}", None)
            try:
                images = resolve_docx_image_evidence(content, word_doc)
            except Exception as exc:
                raise UnreadableOriginal(f"DOCX 内嵌图像损坏: {exc}", None) from exc
            wb = word_document_to_workbook(word_doc)
            docx_map = _DocxLocatorMap(word_doc, wb, images)
            issue: CarrierOpenIssue | None = None
            if docx_contract is not None:
                if not wb.worksheets:
                    issue = CarrierOpenIssue(kind="missing_table", reason="DOCX 未包含可审核表格。")
                else:
                    scored = [(_score_docx_sheet(ws, docx_contract), ws) for ws in wb.worksheets]
                    best_score = max(score for score, _ in scored)
                    if best_score[2] < docx_contract.minimum_anchor_hits:
                        issue = CarrierOpenIssue(kind="missing_table", reason=f"DOCX 未找到满足 {docx_contract.title} 结构契约的主表。")
                    else:
                        winners = [ws for score, ws in scored if score == best_score]
                        if len(winners) != 1:
                            titles = ", ".join(ws.title for ws in winners)
                            issue = CarrierOpenIssue(kind="ambiguous_table", reason=f"DOCX 主表候选存在歧义: {titles}")
                        else:
                            winners[0].title = docx_contract.title
                            for named_title, anchors, min_hits in docx_contract.named_tables:
                                cands = [(sum(_norm_docx_text(a) in _sheet_all_text(ws) for a in anchors), ws) for ws in wb.worksheets if ws.title != docx_contract.title]
                                if cands:
                                    top = max(score for score, _ in cands)
                                    if top >= min_hits:
                                        top_sheets = [ws for score, ws in cands if score == top]
                                        if len(top_sheets) != 1:
                                            names = ", ".join(ws.title for ws in top_sheets)
                                            issue = CarrierOpenIssue(kind="ambiguous_table", reason=f"DOCX 附表 {named_title} 候选存在歧义: {names}")
                                            break
                                        top_sheets[0].title = named_title
            carrier = CarrierWorkbook(doc=doc, workbook=wb, source_format="docx", issue=issue, docx_map=docx_map)
            carrier._owned_books.append(wb)
            yield carrier
            return

        raise UnreadableOriginal("该检查程序尚不支持此原件格式。", None)
    finally:
        if carrier is not None:
            carrier.close()


@contextmanager
def open_related_carriers(
    batch: GroupContextInput,
    target_carrier: CarrierWorkbook,
    doc_type_name: str,
    *,
    doc_type: PpapDocumentType | None = None,
    point_id: str | None = None,
) -> Iterator[tuple[tuple[CarrierWorkbook, ...], SupplyDefect | None]]:
    """Open all submitted related originals of ``doc_type_name``.

    - Frozen unavailable related file or IO/conversion failure -> raises ``UnreadableOriginal`` (``ERR``).
    - No related file submitted -> yields ``((), SupplyDefect(mode="missing", ...))``.
    - Readable related files -> yields ``(carriers, None)``.
    """
    unavailable = batch.unavailable_files or {}
    if doc_type_name in unavailable.values() or None in unavailable.values():
        raise UnreadableOriginal("本轮冻结关联资料无法读取，不能完成本项核对。", None)

    items: list[AuditInput] = [item for item in batch.get_files_by_type(doc_type_name) if item.audit_id != target_carrier.file_version_id]
    if not items:
        checked_versions = tuple(sorted(batch.by_audit_id)) or (target_carrier.file_version_id,)
        defect = SupplyDefect(
            point_id=point_id or f"missing-{compact(doc_type_name) or 'doc'}",
            merge_scope="file",
            mode="missing",
            document=doc_type_name,
            checked_versions=checked_versions,
            sources=(target_carrier.fallback_source(),),
        )
        yield (), defect
        return

    with ExitStack() as stack:
        opened: list[CarrierWorkbook] = []
        for item in items:
            metadata = item.file_metadata or {}
            version = str(metadata.get("file_version_id") or item.audit_id)
            path = Path(str(item.file_url))
            if not path.is_file():
                raise UnreadableOriginal("本轮冻结关联资料无法读取，不能完成本项核对。", None)
            expected_sha = metadata.get("source_sha256") or metadata.get("sha256")
            if expected_sha and hashlib.sha256(path.read_bytes()).hexdigest() != expected_sha:
                raise UnreadableOriginal("本轮冻结关联资料已变化，不能完成本项核对。", None)
            rel_doc = Original(version, path)
            try:
                rel_carrier = stack.enter_context(open_carrier_workbook(rel_doc, doc_type=doc_type))
            except UnreadableOriginal as exc:
                raise UnreadableOriginal("本轮冻结关联资料无法读取，不能完成本项核对。", None) from exc
            if rel_carrier.issue is not None or rel_carrier.workbook is None:
                raise UnreadableOriginal("本轮冻结关联资料无法读取，不能完成本项核对。", None)
            opened.append(rel_carrier)
        yield tuple(opened), None


def unique_point_id(seen: set[str], base: str) -> str:
    clean = base.strip() or "point"
    if clean not in seen:
        seen.add(clean)
        return clean
    index = 2
    while f"{clean}#{index}" in seen:
        index += 1
    candidate = f"{clean}#{index}"
    seen.add(candidate)
    return candidate


def complete_scope_from(scope: ReadScope | None, *fallback_sources: EvidenceSource) -> ReadScope:
    if scope is not None and scope.is_complete:
        if scope.searched_sources or not fallback_sources:
            return scope
        return scope.model_copy(update={"searched_sources": tuple(dict.fromkeys(fallback_sources))})
    total = max(1, scope.total if scope is not None else 1)
    searched = tuple(dict.fromkeys([*(scope.searched_sources if scope is not None else ()), *fallback_sources]))
    return ReadScope(total=total, checked=total, unread=(), searched_sources=searched)


def issue_proof(carrier: CarrierWorkbook, *, rule_text: str, requirement: str, preferred_quotes: Sequence[str] = ()) -> ClauseProof:
    """Convert a CarrierOpenIssue (PDF unconfirmed table or DOCX missing/ambiguous table) into a ClauseProof."""
    assert carrier.issue is not None
    src = carrier.fallback_source()
    if carrier.issue.kind == "unable":
        gap = UnreadGap(point_id="table-unconfirmed", scope_label=requirement, reason=carrier.issue.reason, sources=(src,))
        return ClauseProof(outcomes=(Undetermined(gap=gap),))
    scope = ReadScope(total=1, checked=1, unread=(), searched_sources=(src,))
    defect = ScopeDefect(
        point_id="docx-table-structure",
        requirement=requirement,
        observation=carrier.issue.reason,
        rule_quote=quote_clause(rule_text, *preferred_quotes),
        scope=scope,
        sources=(src,),
    )
    return ClauseProof(outcomes=(Violated(defect=defect),), scope=scope)


def violated_non_empty(
    carrier: CarrierWorkbook,
    *,
    point_id: str,
    field: str,
    source: EvidenceSource,
    blank_tokens: Sequence[str] = (),
    rule_text: str,
    preferred_quotes: Sequence[str] = (),
    merge_scope: MergeScope = "clause",
    scope: ReadScope | None = None,
    observation: str | None = None,
) -> Violated:
    translated = carrier.translate_source(source)
    rq = quote_clause(rule_text, *preferred_quotes)
    actual = translated.excerpt
    expect = NonEmptyExpect(blank_tokens=tuple(blank_tokens))
    can_use_target = (
        translated.file_version_id == carrier.file_version_id
        and expect.is_violated_by(actual)
        and not (isinstance(translated.locator, PdfPage) and not actual.strip())
        and not isinstance(translated.locator, ExcelRange)
    )
    if can_use_target:
        return Violated(
            defect=TargetDefect(
                point_id=point_id,
                merge_scope=merge_scope,
                field=field,
                source=translated,
                actual=actual,
                expect=expect,
                rule_quote=rq,
            )
        )
    obs = observation or (f"“{field}”填写为“{actual.strip()}”，未填写有效值" if actual.strip() else f"“{field}”为空白")
    witness = translated if not (isinstance(translated.locator, PdfPage) and not actual.strip()) else carrier.fallback_source()
    return Violated(
        defect=ScopeDefect(
            point_id=point_id,
            merge_scope=merge_scope,
            requirement=f"“{field}”必须填写有效内容",
            observation=obs,
            rule_quote=rq,
            scope=complete_scope_from(scope, witness),
            sources=(witness,),
        )
    )


def violated_in_set(
    carrier: CarrierWorkbook,
    *,
    point_id: str,
    field: str,
    source: EvidenceSource,
    allowed: Sequence[str],
    case_insensitive: bool = True,
    compact_match: bool = True,
    rule_text: str,
    preferred_quotes: Sequence[str] = (),
    merge_scope: MergeScope = "clause",
    scope: ReadScope | None = None,
    observation: str | None = None,
) -> Violated:
    translated = carrier.translate_source(source)
    rq = quote_clause(rule_text, *preferred_quotes)
    actual = translated.excerpt
    expect = InSetExpect(allowed=tuple(allowed), case_insensitive=case_insensitive, compact_match=compact_match)
    if translated.file_version_id == carrier.file_version_id and actual.strip() and not isinstance(translated.locator, ExcelRange) and expect.is_violated_by(actual):
        return Violated(
            defect=TargetDefect(
                point_id=point_id,
                merge_scope=merge_scope,
                field=field,
                source=translated,
                actual=actual,
                expect=expect,
                rule_quote=rq,
            )
        )
    obs = observation or f"“{field}”实际为“{actual.strip() or '空白'}”，不在允许值（{'、'.join(allowed)}）内"
    return Violated(
        defect=ScopeDefect(
            point_id=point_id,
            merge_scope=merge_scope,
            requirement=f"“{field}”应为{'、'.join(allowed)}之一",
            observation=obs,
            rule_quote=rq,
            scope=complete_scope_from(scope, translated),
            sources=(translated,),
        )
    )


def violated_in_bounds(
    carrier: CarrierWorkbook,
    *,
    point_id: str,
    field: str,
    source: EvidenceSource,
    value: Decimal,
    unit: str,
    lower: Decimal | None = None,
    upper: Decimal | None = None,
    lower_inclusive: bool = True,
    upper_inclusive: bool = True,
    rule_text: str,
    preferred_quotes: Sequence[str] = (),
    unit_sources: Sequence[EvidenceSource] = (),
    merge_scope: MergeScope = "clause",
    scope: ReadScope | None = None,
    requirement: str | None = None,
    observation: str | None = None,
) -> Violated:
    translated = carrier.translate_source(source)
    translated_units = tuple(carrier.translate_source(s) for s in unit_sources)
    rq = quote_clause(rule_text, *preferred_quotes)
    actual = translated.excerpt
    expect = InBoundsExpect(
        value=value,
        unit=unit,
        lower=lower,
        upper=upper,
        lower_inclusive=lower_inclusive,
        upper_inclusive=upper_inclusive,
    )
    if translated.file_version_id == carrier.file_version_id and actual.strip() and not isinstance(translated.locator, ExcelRange) and expect.is_violated_by(actual):
        return Violated(
            defect=TargetDefect(
                point_id=point_id,
                merge_scope=merge_scope,
                field=field,
                source=translated,
                actual=actual,
                expect=expect,
                rule_quote=rq,
                unit_sources=translated_units,
            )
        )
    limits = []
    if lower is not None:
        limits.append(f"{'≥' if lower_inclusive else '>'} {lower} {unit}")
    if upper is not None:
        limits.append(f"{'≤' if upper_inclusive else '<'} {upper} {unit}")
    req = requirement or f"“{field}”应满足 {' 且 '.join(limits)}"
    obs = observation or f"“{field}”实际为 {value} {unit}，超出范围"
    all_sources = tuple(dict.fromkeys([translated, *translated_units]))
    return Violated(
        defect=ScopeDefect(
            point_id=point_id,
            merge_scope=merge_scope,
            requirement=req,
            observation=obs,
            rule_quote=rq,
            scope=complete_scope_from(scope, *all_sources),
            sources=all_sources,
        )
    )


def violated_equals(
    carrier: CarrierWorkbook,
    *,
    point_id: str,
    field: str,
    source: EvidenceSource,
    authority_value: str,
    authority_source: EvidenceSource,
    authority_role: str,
    case_insensitive: bool = False,
    compact_match: bool = True,
    rule_text: str,
    preferred_quotes: Sequence[str] = (),
    merge_scope: MergeScope = "clause",
    scope: ReadScope | None = None,
    observation: str | None = None,
) -> Violated:
    translated = carrier.translate_source(source)
    rq = quote_clause(rule_text, *preferred_quotes)
    actual = translated.excerpt
    auth_val = authority_value.strip()
    expect = EqualsExpect(
        authority_value=auth_val,
        authority_source=authority_source,
        authority_role=authority_role,
        case_insensitive=case_insensitive,
        compact_match=compact_match,
    )
    distinct_loc = (translated.file_version_id, translated.locator) != (authority_source.file_version_id, authority_source.locator)
    auth_in_excerpt = bool(auth_val) and "".join(auth_val.split()) in "".join(authority_source.excerpt.split())
    if (
        translated.file_version_id == carrier.file_version_id
        and distinct_loc
        and auth_in_excerpt
        and actual.strip()
        and not isinstance(translated.locator, ExcelRange)
        and expect.is_violated_by(actual)
    ):
        return Violated(
            defect=TargetDefect(
                point_id=point_id,
                merge_scope=merge_scope,
                field=field,
                source=translated,
                actual=actual,
                expect=expect,
                rule_quote=rq,
            )
        )
    obs = observation or f"“{field}”为“{actual.strip() or '空白'}”，与{authority_role}“{auth_val}”不一致"
    all_sources = tuple(dict.fromkeys([translated, authority_source]))
    return Violated(
        defect=ScopeDefect(
            point_id=point_id,
            merge_scope=merge_scope,
            requirement=f"“{field}”应与{authority_role}（{auth_val}）一致",
            observation=obs,
            rule_quote=rq,
            scope=complete_scope_from(scope, *all_sources),
            sources=all_sources,
        )
    )


def violated_conflict(
    *,
    point_id: str,
    field: str,
    left_role: str,
    right_role: str,
    left_value: str,
    right_value: str,
    left_source: EvidenceSource,
    right_source: EvidenceSource,
    extra_sources: Sequence[EvidenceSource] = (),
    rule_text: str = "",
    preferred_quotes: Sequence[str] = (),
    merge_scope: MergeScope = "clause",
    scope: ReadScope | None = None,
) -> Violated:
    lv, rv = left_value.strip(), right_value.strip()
    distinct_roles_values = left_role.strip() != right_role.strip() and bool(lv) and bool(rv) and lv != rv
    distinct_locs = (left_source.file_version_id, left_source.locator) != (right_source.file_version_id, right_source.locator)
    left_ok = left_source.kind != "structure" or "".join(lv.split()) in "".join(left_source.excerpt.split())
    right_ok = right_source.kind != "structure" or "".join(rv.split()) in "".join(right_source.excerpt.split())
    if distinct_roles_values and distinct_locs and left_ok and right_ok:
        return Violated(
            defect=ConflictDefect(
                point_id=point_id,
                merge_scope=merge_scope,
                field=field,
                left_role=left_role,
                right_role=right_role,
                left_value=lv,
                right_value=rv,
                left_source=left_source,
                right_source=right_source,
                extra_sources=tuple(extra_sources),
            )
        )
    sources = tuple(dict.fromkeys([left_source, right_source, *extra_sources]))
    return Violated(
        defect=ScopeDefect(
            point_id=point_id,
            merge_scope=merge_scope,
            requirement=f"{left_role}与{right_role}的“{field}”应保持一致",
            observation=f"{left_role}为“{lv or '空白'}”，{right_role}为“{rv or '空白'}”，两者不一致",
            rule_quote=quote_clause(rule_text, *preferred_quotes),
            scope=complete_scope_from(scope, *sources),
            sources=sources,
        )
    )


def violated_scope(
    carrier: CarrierWorkbook,
    *,
    point_id: str,
    requirement: str,
    observation: str,
    rule_text: str,
    preferred_quotes: Sequence[str] = (),
    sources: Sequence[EvidenceSource] = (),
    merge_scope: MergeScope = "clause",
    scope: ReadScope | None = None,
) -> Violated:
    translated = tuple(dict.fromkeys(carrier.translate_source(s) for s in sources)) or (carrier.fallback_source(),)
    return Violated(
        defect=ScopeDefect(
            point_id=point_id,
            merge_scope=merge_scope,
            requirement=requirement,
            observation=observation,
            rule_quote=quote_clause(rule_text, *preferred_quotes),
            scope=complete_scope_from(scope, *translated),
            sources=translated,
        )
    )


def undetermined_unread(
    carrier: CarrierWorkbook,
    *,
    point_id: str,
    scope_label: str,
    reason: str,
    sources: Sequence[EvidenceSource] = (),
    merge_scope: MergeScope = "clause",
) -> Undetermined:
    translated = tuple(dict.fromkeys(carrier.translate_source(s) for s in sources))
    return Undetermined(
        gap=UnreadGap(
            point_id=point_id,
            merge_scope=merge_scope,
            scope_label=scope_label,
            reason=reason,
            sources=translated,
        )
    )


def undetermined_rule(
    carrier: CarrierWorkbook,
    *,
    point_id: str,
    rule_text: str,
    preferred_quotes: Sequence[str] = (),
    question: str,
    sources: Sequence[EvidenceSource] = (),
    merge_scope: MergeScope = "clause",
) -> Undetermined:
    translated = tuple(dict.fromkeys(carrier.translate_source(s) for s in sources)) or (carrier.fallback_source(),)
    return Undetermined(
        gap=RuleGap(
            point_id=point_id,
            merge_scope=merge_scope,
            rule_quote=quote_clause(rule_text, *preferred_quotes),
            question=question,
            sources=translated,
        )
    )


def met_outcome(carrier: CarrierWorkbook, *witnesses: EvidenceSource, summary: str = "") -> Met:
    translated = tuple(dict.fromkeys(carrier.translate_source(s) for s in witnesses)) or (carrier.fallback_source(),)
    return Met(witnesses=translated, summary=summary)


def na_outcome(carrier: CarrierWorkbook, basis: str, *witnesses: EvidenceSource) -> NotApplicable:
    translated = tuple(dict.fromkeys(carrier.translate_source(s) for s in witnesses)) or (carrier.fallback_source(),)
    return NotApplicable(basis=basis, witnesses=translated)


def finish_carrier(
    carrier: CarrierWorkbook,
    outcomes: Sequence[PointOutcome],
    *,
    scope: ReadScope | None = None,
    notes: Sequence[str] = (),
    extra_diagnostics: Sequence[EvidenceDiagnostic] = (),
) -> ClauseProof | PreparedProof:
    clean_notes = tuple(n.strip() for n in notes if n and n.strip())
    translated_scope = carrier.translate_scope(scope) if scope is not None else None
    proof = ClauseProof(outcomes=tuple(outcomes), notes=clean_notes, scope=translated_scope)
    prepared = carrier.prepared_evidence(proof, extra_diagnostics=extra_diagnostics)
    return PreparedProof(proof=proof, evidence=prepared) if prepared is not None else proof
