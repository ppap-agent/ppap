"""Read source-addressed facts from tables, Word paragraphs and PDF text blocks."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, cast

from documents.contracts import FileRef
from documents.conversion import convert_pdf_to_excel_auto
from documents.excel import load_excel_workbook
from documents.files.printed import printed_text_blocks
from documents.files.text_rows import has_word_headers_or_media, page_scanned
from documents.original import Original, scalar
from documents.pdf import PdfSpec
from documents.table.address import col_number, ref
from openpyxl import Workbook
from openpyxl.utils.cell import coordinate_to_tuple

from audit.clauses import UnreadableOriginal
from audit.contracts import AuditEvidence, EvidenceDiagnostic, EvidenceSource
from audit.engine.checkers.pdf_evidence import conversion_limitation, evidence_from_conversion
from audit.engine.rule_engine import RuleContext, Sheet
from audit.engine.runtime import get_runtime
from audit.evidence import cell_locator
from audit.models import ExcelSheet, Locator, PdfPage, coerce_locator
from audit.tools.audit_ir import Read, Unread
from audit.tools.compare import compact
from audit.tools.scan_transcription import Manifest, TranscribedPage, page_span, readable_pdf, same_text, unread_scan_pages


class FormInputError(OSError):
    """The original could not be opened by its table or PDF text reader."""


@contextmanager
def native_workbook(path: str) -> Iterator[Workbook]:
    """Borrow a runtime workbook, or own and close the local read."""
    runtime = get_runtime()
    try:
        book = runtime.load_workbook_auto(FileRef(location=path)) if runtime else load_excel_workbook(path)
    except Exception as exc:
        raise FormInputError("cannot_read_original") from exc
    if not isinstance(book, Workbook):
        raise FormInputError("invalid_workbook")
    try:
        yield book
    finally:
        if runtime is None:
            book.close()


def _flowchart_only(page: TranscribedPage) -> bool:
    """Two page reads can exclude table rows, never confirm the arrows or the surrounding text."""
    first, second = page.readings
    if first.tables or second.tables or not same_text(first.title, second.title):
        return False
    title = first.title or ""
    if "流程图" not in compact(title) and not re.search(r"\bflow(?:\s+[a-z]+){0,2}\s*(?:chart|diagram)\b", title, re.I):
        return False
    return all(
        read.header and not any(re.search(r"工序名称|机器/装置|评价/测量技术|processname|machineformfg|measurementtechnique", compact(field.label) + compact(field.value)) for field in read.header)
        for read in page.readings
    )


def flowchart_sections(doc: Original, titles: tuple[str, ...], *, workbook: Workbook | None = None) -> Iterator[Read[str | int] | Unread]:
    """Only a native chart section can supply a table. A transcribed diagram does not establish its edges."""
    import fitz

    from audit.tools.locate import source_title_location, title_matcher

    version = doc.file_version_id
    matches = title_matcher(titles)
    if matches is None:
        return
    suffix = doc.path.suffix.lower()
    if suffix in {".xlsx", ".xlsm", ".xls"}:
        with nullcontext(workbook) if workbook is not None else native_workbook(str(doc.path)) as book:
            for sheet in book.worksheets:
                if sheet.sheet_state != "visible":
                    continue
                if matches(sheet.title):
                    yield Read(sheet.title, evidence_source(version, ExcelSheet(sheet=sheet.title), ""))
                    continue
                # Printed titles are also valid on a tab named after its revision.
                for row in sheet.iter_rows(max_row=min(5, sheet.max_row)):
                    filled = [cell for cell in row if compact(cell.value)]
                    if not filled:
                        continue
                    if len(filled) == 1 and matches(filled[0].value):
                        cell = filled[0]
                        yield Read(sheet.title, evidence_source(version, cell_locator(suffix, sheet.title, cell.row, cell.column), cell.value))
                    break
        return
    if suffix != ".pdf":
        return
    _, scans = readable_pdf(doc.path, version=version)
    failures = {f.page: f.failure for f in scans.failed}
    with fitz.open(doc.path) as original:
        for page in original:
            number = page.number + 1
            site = PdfPage(page=number)
            if not page_scanned(page):
                covered: list[fitz.Rect] = []
                blocks = [{"text": block[4]} for block in printed_text_blocks(page, obscured=covered)]
                if title := source_title_location({"pages": [{"page": number, "blocks": blocks}]}, titles):
                    yield Read(number, evidence_source(version, site, title[1]))
                elif covered:
                    yield Unread("页面有遮挡，需核实是否包括过程流程图。", evidence_source(version, site, ""))
                elif any(matches(block["text"]) for block in blocks):
                    yield Unread("页内另有流程图标题，需核实其范围及对应的工序。", evidence_source(version, site, ""))
                continue
            observed = scans.page(number)
            frame = evidence_source(version, site, "", visual=True)
            if observed is None:
                yield Unread("扫描页内容未核实，不能排除随附的过程流程图。", frame, failures.get(number))
                continue
            # Tables can share a page with a diagram. Inspect each title, not the table count.
            for view in observed.readings:
                labels = [view.title, *(t.title for t in view.tables)]
                labels.extend(field.label for field in view.header if field.value == "")
                for table in view.tables:
                    for row in (table.columns, *table.rows[:2]):
                        fields = [value for value in row if compact(value)]
                        if len(fields) == 1:
                            labels.extend(fields)
                if any(matches(value) for value in labels):
                    reason = "需核实随附流程图的主工序、连线及对应失效分析。" if _flowchart_only(observed) else "需核实流程图标题、范围及对应失效分析。"
                    yield Unread(reason, frame, failures.get(number))
                    break
            else:
                if not any(view.title or view.tables for view in observed.readings):
                    yield Unread("扫描附页没有可辨的表名或图名，需核实是否有过程流程图。", frame, failures.get(number))


@contextmanager
def table_view(doc: Original, layout: PdfSpec, rows_only: bool = False, *, native_only: bool = False) -> Iterator[tuple[Any, AuditEvidence | None, str]]:
    """Open the native workbook or prepared PDF tables. Release only workbooks owned by this call.

    A PDF is read from its readable copy: scanned table pages the vision model transcribed are read like native
    pages, at the same page numbers (`audit.tools.scan_transcription`). Use the original when
    the caller already accounts for the image cells separately.
    """
    if doc.path.suffix.lower() != ".pdf":
        with native_workbook(str(doc.path)) as workbook:
            yield workbook, None, ""
        return
    runtime = get_runtime()
    book = None
    try:
        readable, manifest = (str(doc.path), Manifest()) if native_only else readable_pdf(doc.path, version=doc.file_version_id)
        file = FileRef(location=readable)
        artifact = runtime.convert_pdf_to_excel(file, spec=layout, doc_type=None) if runtime else convert_pdf_to_excel_auto(file, spec=layout, doc_type=None)
        with closing(artifact):
            conversion = _page_only(evidence_from_conversion(artifact, file_version_id=doc.file_version_id), set(manifest.pages), doc.file_version_id)
            _, gap = conversion_limitation(artifact, doc.file_version_id)
            unread = [] if native_only else unread_scan_pages(readable, manifest)
            if rows_only and unread:
                diagrams = {p.page for p in manifest.transcribed if _flowchart_only(p)}
                unread = [number for number in unread if number not in diagrams]
            if unread:
                gap = f"第{page_span(unread)}页扫描内容未读清，请核实原页。" + gap
            if artifact.success and artifact.xlsx_path:
                book = load_excel_workbook(artifact.xlsx_path)
    except Exception as exc:
        raise FormInputError("cannot_read_original") from exc
    try:
        yield book, conversion, gap
    finally:
        if book is not None:
            book.close()


def _page_only(evidence: AuditEvidence, pages: set[int], version: str) -> AuditEvidence:
    """A transcribed page's tables were drawn by this run: its location is the original page, never a region of the drawing."""
    if not pages:
        return evidence
    sources: list[EvidenceSource] = []
    for source in evidence.sources:
        located = source.locator
        if source.file_version_id == version and isinstance(located, PdfPage) and located.page in pages:
            source = source.model_copy(update={"kind": "visual", "locator": PdfPage(page=located.page)})
        if source not in sources:
            sources.append(source)
    kinds = {source.kind for source in sources}
    return evidence.model_copy(update={"sources": tuple(sources), "used": "both" if len(kinds) == 2 else next(iter(kinds), "none")})


def blank(value: object) -> bool:
    return value is None or isinstance(value, str) and not value.strip()


def decimal_value(value: object) -> Decimal | None:
    """Read a finite decimal. A percent string is divided by 100. Booleans are unknown."""
    text = str(value).strip()
    if "_" in text:  # Decimal accepts Python digit separators, which are not written decimal digits.
        return None
    try:
        result = Decimal(text.removesuffix("%"))
    except InvalidOperation:
        return None
    if not result.is_finite():
        return None
    return result / 100 if text.endswith("%") else result


def located_text(data: dict[str, Any], cell_location: Callable[..., dict] | None = None) -> Iterator[tuple[str, dict]]:
    """Yield each known nonblank anchor, paragraph and page block with its original location."""
    if cell_location is None:

        def cell_location(table, row, column, fact):
            return cell_locator(data["source"]["format"], table["id"], row, column).model_dump(mode="json")

    for table in data.get("tables", []):
        seen = set()
        for address, fact in table["cells"].items():
            anchor = fact.get("anchor", address)
            if anchor in seen or fact.get("state") != "known" or blank(fact.get("value")):
                continue
            seen.add(anchor)
            match = re.fullmatch(r"([A-Z]+)(\d+)", address)
            if match:
                yield str(fact["value"]), cell_location(table, int(match[2]), col_number(match[1]), fact)
    for paragraph in data.get("paragraphs", []):
        if paragraph.get("text", "").strip():
            yield paragraph["text"], {"kind": "docx_paragraph", "paragraph": int(paragraph["location"].split(":")[1])}
    for page in data.get("pages", []):
        for index, block in enumerate(page.get("blocks", []), 1):
            if block.get("text", "").strip():
                yield block["text"], {"kind": "pdf_block", "page": page["page"], "block": index}


def has_unread_content(data: dict[str, Any], *, unread_visual: bool) -> bool:
    """True when graphics, unobserved pages or indeterminate cells can still contain a fact."""
    return (
        unread_visual
        or any(table.get("visual_evidence") or any(item.get("state") != "known" for item in table["cells"].values()) for table in data.get("tables", []))
        or any(page.get("image_count", 0) or page.get("state") not in {None, "known"} for page in data.get("pages", []))
    )


@dataclass
class FormText:
    """Searchable native text and the limits of an absence claim on the original."""

    entries: list[tuple[str, dict]]
    unread: bool
    search_areas: list[tuple[dict, str]]

    def rows_by_part(self) -> dict[tuple[str, str | int], dict[tuple[int, int], list[tuple[str, dict]]]]:
        """Group fields by their sheet, table, body or page, then by source row and line."""
        groups: dict[tuple[str, str | int], dict[tuple[int, int], list[tuple[str, dict]]]] = {}
        for value, loc in self.entries:
            kind = loc["kind"]
            if kind not in {"xlsx_cell", "xls_cell", "pdf_block", "docx_cell", "docx_paragraph"}:
                continue
            if kind in {"xlsx_cell", "xls_cell"}:
                group, row = ("sheet", loc["sheet"]), coordinate_to_tuple(loc["cell"])[0]
            elif kind == "docx_cell":
                group, row = ("table", loc["table"]), loc["row"]
            elif kind == "docx_paragraph":
                group, row = ("body", 0), loc["paragraph"]
            else:
                group, row = ("page", loc["page"]), loc["block"]
            for n, line in enumerate(value.splitlines() or [value]):
                if line.strip():
                    groups.setdefault(group, {}).setdefault((row, n), []).append((line, loc))
        return groups

    def field_values(self, aliases: tuple[str, ...], witness: Callable[[dict, str], object], *, bind: Callable[[str, dict, str], None] | None = None) -> list[str]:
        """Read named fields inline or in the immediately adjacent table cell. Cite the label and value."""
        wanted = {compact(name) for name in aliases}
        values = []
        for rows in self.rows_by_part().values():
            for entries in rows.values():
                for index, (text, loc) in enumerate(entries):
                    parts = re.split(r"[:：]", text, maxsplit=1)
                    if compact(parts[0]) not in wanted:
                        continue
                    witness(loc, text)
                    value = parts[1].strip() if len(parts) == 2 else ""
                    if value:
                        values.append(value)
                        if bind is not None:
                            bind(value, loc, text)
                        continue
                    if index + 1 < len(entries):
                        neighbor, other = entries[index + 1]
                        if loc["kind"] == "docx_cell":
                            adjacent = other["column"] == loc["column"] + 1
                        elif loc["kind"] in {"xlsx_cell", "xls_cell"}:
                            adjacent = coordinate_to_tuple(other["cell"])[1] == coordinate_to_tuple(loc["cell"])[1] + 1
                        else:
                            adjacent = False
                        if adjacent:
                            witness(other, neighbor)
                            value = neighbor.strip()
                            if bind is not None:
                                bind(value, other, neighbor)
                    values.append(value)
        return values

    def cite_scope(self, record: Callable[[dict, str], object]) -> None:
        for area, inspected in self.search_areas:
            record(area, inspected)


def read_form_text(doc: Original) -> FormText:
    try:
        data = doc.snapshot
        suffix = data["source"]["format"]

        # The text in a drawing or PDF page retains its page and block. A converted cell
        # cannot make an unobserved title or signature field on that page disappear.
        text = {"pages": data["pages"]} if suffix == ".pdf" else data
        entries = list(located_text(text))
        unseen = suffix == ".xls" or suffix == ".docx" and has_word_headers_or_media(doc.path)
        unread = has_unread_content(data, unread_visual=unseen)
        if suffix == ".pdf":
            areas = [({"kind": "pdf_page", "page": page["page"]}, "") for page in data["pages"]]
        elif suffix == ".docx":
            areas = [({"kind": "file_version", "part": "word/document.xml"}, "")]
        else:
            areas = [({"kind": "xlsx_range", "sheet": table["id"], "start": "A1", "end": ref(max(1, table["rows"]), max(1, table["cols"]))}, "") for table in data["tables"]]
        return FormText(entries, unread, areas)
    except Exception as exc:
        raise UnreadableOriginal(f"无法读取{doc.path.suffix[1:].upper()}原件，未取得审核结论。", None) from exc


def evidence_source(version: str, locator: Locator | Mapping[str, Any], value: object, *, visual: bool = False) -> EvidenceSource:
    """Attach the frozen file identity and the observed excerpt to a native locator."""
    return EvidenceSource(
        kind="visual" if visual else "structure",
        file_version_id=version,
        locator=coerce_locator(locator),
        source_sha256=locator.get("source_sha256") if isinstance(locator, Mapping) else None,
        excerpt=("" if value is None else str(scalar(value)))[:500],
    )


def labelled_values(sheet: Sheet, aliases: tuple[str, ...], *, rows: int, columns: int, witness: Callable[[Any, str], None] | None = None) -> list[str]:
    """Values written right of each label cell, or after "label:" inside the same cell, anywhere on the sheet."""
    wanted = {compact(alias) for alias in aliases}
    values = []
    for cell in sheet.scan_non_empty(row_min=1, row_max=rows, col_min=1, col_max=columns):
        raw = unicodedata.normalize("NFKC", str(cell.value()))
        if compact(raw) in wanted:
            found = cell.find_right(max_offset=8)
            if found is not None:
                values.append(str(found.value()).strip())
                if witness is not None:
                    witness(found, values[-1])
            continue
        match = re.match(r"\s*(.+?)\s*[:：]\s*(.+)", raw, re.S)
        if match and compact(match.group(1)) in wanted:
            values.append(match.group(2).strip())
            if witness is not None:
                witness(cell, values[-1])
    return values


def worksheets(ctx: RuleContext) -> list[Sheet]:
    """Read each worksheet in source order, using the same evidence scope."""
    return [Sheet(ctx, ws) for ws in ctx.workbook.worksheets]


def original_evidence(source_format: str, sources: Sequence[EvidenceSource], *, prepared_format: str | None = None) -> AuditEvidence:
    kinds = {item.kind for item in sources}
    return AuditEvidence(
        required="structure_or_visual",
        used="both" if len(kinds) > 1 else sources[0].kind if sources else "none",
        source_format=cast(Any, source_format),
        prepared_format=cast(Any, prepared_format or ("docx" if source_format == "doc" else source_format)),
        sources=tuple(sources),
        diagnostics=(EvidenceDiagnostic(code="uaes_source_fact", stage="evaluation", severity="info", message="客户原始条款的实际执行结果；未知事实未转为通过。"),),
    )


def add_sources(evidence: AuditEvidence, observed: Sequence[EvidenceSource]) -> AuditEvidence:
    """Attach newly read locations to the evidence."""
    if not observed:
        return evidence
    sources = list(evidence.sources)
    for item in observed:
        if item not in sources:
            sources.append(item)
    kinds = {item.kind for item in sources}
    return evidence.model_copy(update={"sources": tuple(sources), "used": "both" if len(kinds) > 1 else sources[0].kind})
