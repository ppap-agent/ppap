"""Locate source headings and form fields in original documents."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from documents.files.text_rows import has_word_headers_or_media, pdf_page_text, unread_text_reason
from documents.original import Original
from documents.pdf import PdfSpec
from documents.table.address import ref
from documents.table.reader import effective

from audit.clause_scope import ClauseScope
from audit.contracts import AuditEvidence, EvidenceSource
from audit.engine.rule_engine.excel_ops import DefaultExcelOps
from audit.evidence import cell_locator
from audit.tools.compare import compact
from audit.tools.read import FormInputError, evidence_source, has_unread_content, located_text, table_view


def title_key(value: object) -> str:
    normalized = unicodedata.normalize("NFKC", str(value if value is not None else "")).casefold()
    return re.sub(r"[\s:：()（）\[\]【】_.。-]", "", normalized)


def source_title_location(data: dict[str, Any], titles: Iterable[str]) -> dict[str, Any] | None:
    """Find a complete native title; body references and row data are not titles."""
    normalized_titles = {title_key(title) for title in titles} - {""}
    if not normalized_titles:
        return None
    names = "|".join(re.escape(title) for title in sorted(normalized_titles, key=len, reverse=True))
    # A form number and revision can surround a title. Arbitrary words cannot.
    pattern = re.compile(r"(?:(?:apqp|ppap)|[a-z]{0,8}[0-9][0-9/]*[a-z]?)?(?:" + names + r"){1,3}(?:(?:v|rev|revision)[0-9]+[a-z]?)?")

    def matches(value):
        return pattern.fullmatch(title_key(value)) is not None

    own_title_labels = {"标题", "表名", "图名", "文件名称", "文档名称", "title", "documenttitle", "documentname", "tablename"}

    def heading_context(text, current):
        if not text.strip():
            return current
        if title_key(text) in own_title_labels:
            return True
        # A company banner can precede a document's own title. Other native
        # text does not prove that a later block is a heading rather than data.
        return current and re.search(r"(?:公司|company|ltd\.?|limited|inc\.?|gmbh)\s*$", text, re.IGNORECASE) is not None

    for table in data.get("tables", []):
        if matches(table["id"]):
            return {"table": table["id"]}
        own_context = True
        for row in range(1, min(5, table["rows"]) + 1):
            cells: dict[str, tuple[int, dict]] = {}
            for column in range(1, table["cols"] + 1):
                cell = effective(table, row, column)
                if cell["state"] != "known" or title_key(cell.get("value")):
                    cells.setdefault(cell["anchor"], (column, cell))
            for column, observed in cells.values():
                # A title is standalone (merged cells count once), or explicitly
                # labelled as this document's title. Row data is not a title.
                previous = effective(table, row, column - 1) if column > 1 else {}
                own_title = previous.get("state") == "known" and title_key(previous.get("value")) in own_title_labels
                if (len(cells) == 1 and own_context or own_title) and observed["state"] == "known" and matches(observed.get("value")):
                    return {"table": table["id"], "row": row, "column": column}
            if len(cells) == 1:
                _, observed = next(iter(cells.values()))
                own_context = observed["state"] == "known" and heading_context(str(observed.get("value") or ""), own_context)
            elif cells:
                own_context = False
    # DOCX/PDF titles need their native location, not synthetic spreadsheet cells.
    own_context = True
    for index, paragraph in enumerate(data.get("paragraphs", [])[:3], 1):
        text = paragraph.get("text", "")
        if matches(text) and own_context:
            return {"kind": "docx_paragraph", "paragraph": index}
        own_context = heading_context(text, own_context)
    for page in data.get("pages", [])[:1]:
        own_context = True
        for index, block in enumerate(page.get("blocks", [])[:3], 1):
            text = block.get("text", "")
            if matches(text) and own_context:
                return {"kind": "pdf_block", "page": page.get("page", 1), "block": index}
            own_context = heading_context(text, own_context)
    return None


@dataclass(frozen=True)
class FormLabels:
    sources: tuple[EvidenceSource, ...]
    missing: tuple[str, ...]
    unread_reason: str | None
    inline_labels: bool
    scope: ClauseScope | None
    conversion: AuditEvidence | None = None
    conversion_gap: str = ""


def form_labels(doc: Original, title: str, labels: tuple[str, ...], *, layout: PdfSpec, rows: int, columns: int) -> FormLabels:
    """Read Word labels in document order and locate a sign-off row in a table or a PDF text layer."""
    suffix = doc.path.suffix.lower()
    if suffix == ".docx":
        data = doc.snapshot

        def location(table, row, column, _fact):
            return cell_locator(suffix, table["id"], row, column).model_dump(mode="json")

        facts = list(located_text(data, location))
        sources: list[EvidenceSource] = []
        missing_fields = []
        for label in (title, *labels):
            hit = next(((value, at) for value, at in facts if (compact(label) in compact(value) if label == title else compact(value).startswith(compact(label)))), None)
            if hit is None:
                missing_fields.append(label)
                if label == title:
                    break
                continue
            source = evidence_source(doc.file_version_id, hit[1], hit[0])
            if source not in sources:
                sources.append(source)
        unread = missing_fields and has_unread_content(data, unread_visual=has_word_headers_or_media(doc.path))
        return FormLabels(tuple(sources), tuple(missing_fields), "unknown" if unread else None, True, None)

    scope = ClauseScope()
    title_source = None
    signers: dict[str, EvidenceSource] = {}
    ops = DefaultExcelOps()
    with table_view(doc, layout) as (book, conversion, gap):
        for sheet in book.worksheets if book else ():
            by_row: dict[int, dict[str, EvidenceSource]] = {}
            for row, column in ops.iter_filled_cell_positions(sheet, row_min=1, row_max=min(rows, sheet.max_row), col_min=1, col_max=min(columns, sheet.max_column)):
                cell = sheet.cell(row, column)
                text = compact(cell.value)
                matching = [label for label in labels if text.startswith(compact(label))]
                is_title = title_source is None and compact(title) in text
                if matching or is_title:
                    excerpt = str(cell.value).replace("\n", " ").replace("\r", " ").strip()
                    source = evidence_source(doc.file_version_id, {"kind": "xlsx_cell", "sheet": sheet.title, "cell": ref(row, column)}, excerpt)
                    if is_title:
                        title_source = source
                    for label in matching:
                        by_row.setdefault(row, {}).setdefault(label, source)
            for hits in by_row.values():
                if len(hits) > len(signers):
                    signers = hits

    try:
        pages = pdf_page_text(str(doc.path)) if suffix == ".pdf" else []
    except (OSError, RuntimeError, ValueError) as exc:
        raise FormInputError("cannot_read_original") from exc
    page_hits: set[str] = set()
    read = []
    for page, text in enumerate(pages, 1):
        lines = [compact(line) for line in text.splitlines()]
        page_labels = {label for label in labels if any(line.startswith(compact(label)) for line in lines)}
        if compact(title) in compact(text):
            page_labels.add(title)
        if page_labels:
            page_hits.update(page_labels)
            read.append(evidence_source(doc.file_version_id, {"kind": "pdf_page", "page": page}, text))
            scope.record_execution()
    missing: tuple[str, ...] = ()
    if title_source:
        if suffix != ".pdf":
            read.append(title_source)
        scope.record_execution()
    if not title_source and title not in page_hits:
        missing = (title,)
    else:
        for source in signers.values():
            scope.record_execution()
            if suffix != ".pdf" and source not in read:
                read.append(source)
        missing = tuple(label for label in labels if label not in signers and label not in page_hits)
    return FormLabels(tuple(read), missing, unread_text_reason(doc.path) if missing else None, False, scope, conversion, gap)
