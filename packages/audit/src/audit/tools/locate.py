"""Locate source headings and form fields in original documents."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from documents.files.text_rows import has_word_headers_or_media, pdf_page_text, unread_text_reason
from documents.original import Original
from documents.pdf import PdfSpec
from documents.table.address import ref
from documents.table.reader import effective

from audit.contracts import AuditEvidence, EvidenceSource
from audit.engine.rule_engine.excel_ops import DefaultExcelOps
from audit.evidence import cell_locator
from audit.models import ExcelSheet, Locator, PdfBlock, WordParagraph
from audit.tools.compare import compact
from audit.tools.read import FormInputError, evidence_source, has_unread_content, located_text, table_view


def title_key(value: object) -> str:
    normalized = unicodedata.normalize("NFKC", str(value if value is not None else "")).casefold()
    return re.sub(r"[\s:：()（）\[\]【】_.。-]", "", normalized)


def title_matcher(titles: Iterable[str]) -> Callable[[object], bool] | None:
    """Match whole titles, including bilingual headings and revision numbers."""
    normalized_titles = {title_key(title) for title in titles} - {""}
    if not normalized_titles:
        return None
    names = "|".join(re.escape(title) for title in sorted(normalized_titles, key=len, reverse=True))
    # A form number and revision can surround a title. Arbitrary words cannot.
    pattern = re.compile(r"(?:(?:apqp|ppap)|[a-z]{0,8}[0-9][0-9/]*[a-z]?)?(?:" + names + r"){1,3}(?:(?:v|rev|revision)[0-9]+[a-z]?)?")

    def matches(value: object) -> bool:
        return pattern.fullmatch(title_key(value)) is not None

    return matches


def source_title_location(data: dict[str, Any], titles: Iterable[str]) -> tuple[Locator, str] | None:
    """Find a complete native title; body references and row data are not titles."""
    matches = title_matcher(titles)
    if matches is None:
        return None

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
            return ExcelSheet(sheet=table["id"]), ""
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
                    return cell_locator(data["source"]["format"], table["id"], row, column), str(observed["value"])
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
            return WordParagraph(paragraph=index), text
        own_context = heading_context(text, own_context)
    for page in data.get("pages", [])[:1]:
        own_context = True
        for index, block in enumerate(page.get("blocks", [])[:3], 1):
            text = block.get("text", "")
            if matches(text) and own_context:
                return PdfBlock(page=page["page"], block=index), text
            own_context = heading_context(text, own_context)
    return None


@dataclass(frozen=True)
class FormLabels:
    sources: tuple[EvidenceSource, ...]
    missing: tuple[str, ...]
    unread_reason: str | None
    inline_labels: bool
    checks_performed: int | None
    conversion: AuditEvidence | None = None
    conversion_gap: str = ""
    searched: tuple[EvidenceSource, ...] = ()


def _form_role(value: object, label: str) -> bool:
    # A bilingual field may put the translation on a second line. A longer
    # heading such as the supplier's measurement method is not a signing role.
    text, role = compact(str(value).partition("\n")[0]), compact(label)
    return text == role or text.startswith((role + ":", role + "/", role + "签字", role + "签名"))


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
            hit = next(((value, at) for value, at in facts if (compact(label) in compact(value) if label == title else _form_role(value, label))), None)
            if hit is None:
                missing_fields.append(label)
                if label == title:
                    break
                continue
            source = evidence_source(doc.file_version_id, hit[1], hit[0])
            if source not in sources:
                sources.append(source)
        unread = missing_fields and has_unread_content(data, unread_visual=has_word_headers_or_media(doc.path))
        body_scope = (evidence_source(doc.file_version_id, {"kind": "file_version", "part": "word/document.xml"}, ""),) if missing_fields and not unread else ()
        return FormLabels(tuple(sources), tuple(missing_fields), "unknown" if unread else None, True, None, searched=body_scope)

    checks_performed = 0
    title_source = None
    signers: dict[str, EvidenceSource] = {}
    ops = DefaultExcelOps()
    searched: list[EvidenceSource] = []
    conversion_search_clipped = False
    with table_view(doc, layout) as (book, conversion, gap):
        for sheet in book.worksheets if book else ():
            # Roles may be horizontal or vertical. Only combine the final signature block
            # of one report, never roles from another worksheet or an earlier data table.
            last_row, last_column = sheet.max_row, sheet.max_column
            if suffix == ".pdf":
                conversion_search_clipped |= last_row > rows or last_column > columns
                last_row, last_column = min(rows, last_row), min(columns, last_column)
            else:
                # Native Excel uses a sparse cell iterator; a large empty gap does not require walking the rectangle.
                region = {"kind": "xlsx_range", "sheet": sheet.title, "start": "A1", "end": ref(last_row, last_column)}
                searched.append(evidence_source(doc.file_version_id, region, ""))
            block: dict[str, EvidenceSource] = {}
            sheet_title = None
            active_row = None
            hits: dict[str, EvidenceSource] = {}
            for row, column in ops.iter_filled_cell_positions(sheet, row_min=1, row_max=last_row, col_min=1, col_max=last_column):
                cell = sheet.cell(row, column)
                text = compact(cell.value)
                if row != active_row:
                    if active_row is not None:
                        if hits:
                            block.update(hits)
                        else:
                            block = {}
                    active_row, hits = row, {}
                matching = [label for label in labels if _form_role(cell.value, label)]
                is_title = compact(title) in text
                if matching or is_title:
                    excerpt = str(cell.value).replace("\n", " ").replace("\r", " ").strip()
                    source = evidence_source(doc.file_version_id, {"kind": "xlsx_cell", "sheet": sheet.title, "cell": ref(row, column)}, excerpt)
                    if is_title:
                        sheet_title, block = source, {}
                    for label in matching:
                        hits[label] = source
            block.update(hits)
            if sheet_title is not None and (title_source is None or len(block) > len(signers)):
                title_source, signers = sheet_title, block

    try:
        pages = pdf_page_text(str(doc.path)) if suffix == ".pdf" else []
    except (OSError, RuntimeError, ValueError) as exc:
        raise FormInputError("cannot_read_original") from exc
    page_hits: set[str] = set()
    read = []
    native_complete = False
    unbound_roles = False
    for page, text in enumerate(pages, 1):
        searched.append(evidence_source(doc.file_version_id, {"kind": "pdf_page", "page": page}, "已检查原页文字标签"))
        lines = [compact(line) for line in text.splitlines()]
        page_labels = {label for label in labels if any(_form_role(line, label) for line in lines)}
        if compact(title) in compact(text):
            page_labels.add(title)
        if {title, *labels} <= page_labels:
            native_complete = True  # Independent complete roles on this original page, not a PDF-table absence claim.
        if page_labels:
            if title in page_labels:
                if len(page_labels) > len(page_hits):
                    page_hits = page_labels
            else:
                unbound_roles = True
            read.append(evidence_source(doc.file_version_id, {"kind": "pdf_page", "page": page}, text))
            checks_performed += 1
    missing: tuple[str, ...] = ()
    if title_source:
        if suffix != ".pdf":
            read.append(title_source)
        checks_performed += 1
    if not title_source and title not in page_hits:
        missing = (title,)
    else:
        for source in signers.values():
            checks_performed += 1
            if suffix != ".pdf" and source not in read:
                read.append(source)
        missing = tuple(label for label in labels if label not in signers and label not in page_hits)
    uncertain = unread_text_reason(doc.path) if missing else None
    if missing and unbound_roles:
        uncertain = "另页有署名标签，但不能证明属于本报告"
    if missing and conversion_search_clipped and not uncertain:
        uncertain = "转换后表格超出读取范围，不能确认原件缺失"
    absence_scope = tuple(searched) if missing and not (gap or uncertain) else ()
    return FormLabels(tuple(read), missing, uncertain, False, checks_performed, conversion, "" if native_complete else gap, absence_scope)
