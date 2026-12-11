"""Read facts from labelled Excel fields with application-owned provenance."""

from __future__ import annotations

import hashlib
import io
import re
from pathlib import Path
from typing import Any, Callable, Literal, cast
from urllib.parse import unquote, urlparse

import fitz
from openpyxl.utils.cell import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet
from PIL import Image

from audit.contracts import AuditEvidence, AuditInput, EvidenceDiagnostic, EvidenceSource
from audit.engine.checkers.ocr_visual_facts import OcrImage, observe_ocr_images
from audit.engine.rule_engine import RuleContext
from audit.models import ExcelCell


def observe_excel_region(
    audit: AuditInput, sheet: Worksheet, cell_range: str | None, fields: dict[str, str], keywords: tuple[str, ...], *, cache: dict[Any, Any], witness: Callable[..., Any], whole_field: bool = False
) -> dict[str, object]:
    from documents.excel.visual import render_xlsx_field, render_xlsx_pdf, renderable_xlsx
    from documents.ocr.env import ocr_model_name, ocr_openai_api_key, ocr_openai_base_url, ocr_policy_identity

    from audit.engine.file_bytes import load_file_bytes

    original, _ = load_file_bytes(str(audit.file_url))
    digest = hashlib.sha256(original).hexdigest()
    expected = (audit.file_metadata or {}).get("source_sha256") or (audit.file_metadata or {}).get("sha256")
    if (expected and expected != digest) or cache.get("source_sha256", digest) != digest:
        raise ValueError("Frozen Excel identity changed")
    cache["source_sha256"] = digest
    try:
        configured = bool(ocr_model_name() and ocr_openai_api_key() and ocr_openai_base_url())
    except ValueError:
        configured = False
    if not configured:
        return dict.fromkeys(fields)
    normalized = renderable_xlsx(original)
    if not normalized.startswith(b"PK"):
        return dict.fromkeys(fields)
    key = (digest, hashlib.sha256(normalized).hexdigest(), sheet.title, cell_range, tuple(sorted(fields.items())), whole_field, keywords, ocr_policy_identity())
    if key not in cache:
        for previous, value in tuple(cache.items()):
            if not isinstance(previous, tuple) or len(previous) != len(key) or previous[:4] != key[:4] or previous[5:] != key[5:]:
                continue
            if not set(fields.items()).issubset(set(previous[4])):
                continue
            if isinstance(value, Exception):
                cache[key] = value
            else:
                known, recorded = value
                relevant = [(args, kwargs) for args, kwargs in recorded if args[0].get("fact") in fields]
                cache[key] = ({field: known[field] for field in fields}, relevant)
            break
    if key not in cache:
        sources = []
        try:
            region_location: dict[str, Any] = {}
            native_context: str | None = None
            if whole_field:
                from audit.engine.checkers.pdf_field_region import pdf_field_region

                print_key = ("xlsx_pdf", hashlib.sha256(normalized).hexdigest(), sheet.title, cell_range)
                if print_key not in cache:
                    try:
                        cache[print_key] = render_xlsx_pdf(normalized, sheet_name=sheet.title, cell_range=cell_range)
                    except Exception as error:
                        cache[print_key] = error
                pdf = cache[print_key]
                if isinstance(pdf, Exception):
                    raise pdf
                with fitz.open(stream=pdf, filetype="pdf") as document:
                    if len(document) != 1:
                        raise ValueError("Excel field did not render to one page")
                    page = document[0]
                    bounds = pdf_field_region(page, fields)
                    if not any(page.search_for(keyword) for keyword in keywords):
                        cache[key] = (dict.fromkeys(fields), [])
                        return dict.fromkeys(fields)
                    scale = min(4, 4096 / max(bounds.width, bounds.height))
                    data = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=bounds, alpha=False).tobytes("png")
                    native_context = page.get_textbox(bounds)
                    region_location = {"prepared_page": 1, "prepared_bbox": list(bounds), "prepared_sha256": hashlib.sha256(pdf).hexdigest()}
            else:
                if cell_range is None:
                    raise ValueError("An Excel field needs a selected range")
                data = render_xlsx_field(normalized, sheet_name=sheet.title, cell_range=cell_range, keywords=keywords)
            with Image.open(io.BytesIO(data)) as image:
                width, height = image.size
            located = OcrImage(
                data,
                {
                    "kind": "xlsx_field",
                    "sheet": sheet.title,
                    "cell_range": cell_range,
                    "source_sha256": digest,
                    "file_version_id": str((audit.file_metadata or {}).get("file_version_id") or audit.audit_id),
                    "scope": f"xlsx:{sheet.title}:{cell_range or 'worksheet'}",
                    "context": True,
                    "located_region": True,
                    "bbox": [0, 0, width, height],
                    **region_location,
                },
                width,
                height,
            )
            context = native_context if native_context is not None else "\n".join(f"{cell.coordinate}: {cell.value}" for row in sheet[cell_range] for cell in row if cell.value is not None)
            facts = observe_ocr_images([located], fields, lambda *args, **kwargs: sources.append((args, kwargs)), context=context)
            cache[key] = facts, sources
        except Exception as error:
            cache[key] = error
    cached = cache[key]
    if isinstance(cached, Exception):
        raise cached
    facts, sources = cached
    for args, kwargs in sources:
        witness(*args, **kwargs)
    return dict(facts)


def _compact(value: Any) -> str:
    return re.sub(r"[\s:：()（）]", "", str(value or "")).casefold()


_SIGNATURE_LABELS = ("经授权的供方代表签字", "经授权签字", "organization authorized signature", "authorized signature")
_STAMP_LABELS = ("公司名称（公司章）", "公司名称(公司章)", "公司章", "company stamp")
_SIGNATURE_STOPS = ("日期", "date", "代表印刷体姓名", "print name", "电话", "phone", "传真", "fax", "职务", "title", "顾客签字", "customer signature", "公司名称", "认可情况")
_STAMP_STOPS = ("认可情况", "仅供理想使用", "warrant disposition", "for li use only")


def _field_region(sheet: Worksheet, labels: tuple[str, ...], stops: tuple[str, ...], *, block: bool = False) -> str | None:
    labels = tuple(_compact(label) for label in labels)
    anchors = [cell for row in sheet.iter_rows(max_row=min(sheet.max_row, 200), max_col=min(sheet.max_column, 60)) for cell in row if any(_compact(cell.value).startswith(label) for label in labels)]
    if not anchors:
        return None
    first = anchors[0]
    # Bilingual labels can occupy adjacent rows; separate business fields must
    # never be collapsed into the first matching location.
    if any(cell.column != first.column or abs(cell.row - first.row) > 1 for cell in anchors):
        return None
    merged = next((area for area in sheet.merged_cells.ranges if first.coordinate in area), None)
    left, top = first.column, first.row
    label_right = merged.max_col if merged else first.column
    bottom = min(sheet.max_row, 200) if block else max((next((area.max_row for area in sheet.merged_cells.ranges if cell.coordinate in area), cell.row) for cell in anchors))
    right = sheet.max_column
    if not block and right == label_right:
        return None
    stops = tuple(_compact(label) for label in stops)
    for row in sheet.iter_rows(min_row=top, max_row=bottom, min_col=left, max_col=right):
        for cell in row:
            if not any(_compact(cell.value).startswith(stop) for stop in stops):
                continue
            if cell.row == top and cell.column > label_right:
                right = min(right, cell.column - 1)
            elif cell.row > top and cell.column <= right:
                bottom = min(bottom, cell.row - 1)
    if block and sheet.max_row > 200 and bottom == 200:
        return None  # A search limit does not close the business field.
    bottom = max(top, bottom)
    right = max(label_right, right)
    return f"{get_column_letter(left)}{top}:{get_column_letter(right)}{bottom}"


def native_cell_evidence(ctx: RuleContext, location: str) -> AuditEvidence | None:
    reads = ctx.cell_reads()
    if not reads:
        return None
    sources = []
    for version, sheet, row, column in reads:
        sources.append(
            EvidenceSource(
                file_version_id=version or Path(unquote(urlparse(location).path)).name,
                kind="structure",
                locator=ExcelCell(sheet=sheet, cell=f"{get_column_letter(column)}{row}"),
                excerpt=ctx.cell_excerpt(version, sheet, row, column),
            )
        )
    diagnostics: tuple[EvidenceDiagnostic, ...] = ()
    if ctx.cell_reads_truncated():
        diagnostics = (
            EvidenceDiagnostic(
                code="read_locations_truncated",
                stage="structure",
                severity="warning",
                message="本次读取位置超过展示上限。未列出的读取已经执行，展示上限不是完整定位。",
            ),
        )
    suffix = Path(unquote(urlparse(location).path)).suffix.lower().lstrip(".")
    source_format = suffix if suffix in {"xlsx", "xls", "xlsm", "pdf", "docx", "doc"} else "xlsx"
    prepared_format = "xlsx" if source_format in {"pdf", "doc"} else source_format if source_format in {"xlsx", "xls", "xlsm", "docx"} else "xlsx"
    return AuditEvidence(
        required="structure",
        used="structure",
        source_format=cast(Literal["xlsx", "xls", "xlsm", "pdf", "docx", "doc"], source_format),
        prepared_format=cast(Literal["xlsx", "xls", "xlsm", "pdf", "docx"], prepared_format),
        sources=tuple(sources),
        diagnostics=diagnostics,
    )
