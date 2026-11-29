"""Locate source headings and form fields in original documents."""

from __future__ import annotations

from dataclasses import dataclass

from documents.files.text_rows import has_word_headers_or_media, pdf_page_text, unread_text_reason
from documents.pdf import PdfSpec

from audit.clause_scope import ClauseScope
from audit.contracts import AuditEvidence, EvidenceSource
from audit.document_tools import Original, ref
from audit.engine.rule_engine.excel_ops import DefaultExcelOps
from audit.evidence import cell_locator
from audit.tools.compare import compact
from audit.tools.read import FormInputError, evidence_source, has_unread_content, located_text, table_view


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
