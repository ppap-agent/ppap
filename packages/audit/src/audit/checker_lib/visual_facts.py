"""Bounded original visual facts. Business predicates belong to each checker.

These readers inspect graphics, not table contents. PDF text and spreadsheet
cells remain the native readers' responsibility. An unsupported carrier or an
incomplete source does not establish a document-wide fact.
"""

from __future__ import annotations

import hashlib
import math
from io import BytesIO
from pathlib import Path
from typing import Any, Callable

import fitz
from documents.files.printed import printed_text
from documents.images import visible_rgb

from audit.models import ExcelRange, PdfPage
from audit.tools.visual import VisualFactsUnavailable

_MAX_SCOPES = 10
_MAX_IMAGE_PIXELS = 12_000_000
_MAX_TOTAL_PIXELS = 32_000_000


def _source_identity(audit, cache):
    with Path(audit.file_url).open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    metadata = audit.file_metadata or {}
    expected = metadata.get("source_sha256") or metadata.get("sha256")
    key = ("frozen_source", audit.audit_id)
    if (expected and expected != digest) or cache.get(key, digest) != digest:
        raise ValueError("Frozen original identity changed")
    cache[key] = digest
    return digest


def _policy_identity(audit, cache):
    from documents.ocr.env import ocr_policy_identity

    policy = ocr_policy_identity()
    key = ("ocr_policy", audit.audit_id)
    if cache.get(key, policy) != policy:
        raise ValueError("OCR configuration changed during the audit")
    cache[key] = policy
    return policy


def _pdf_images(audit, digest, region: PdfPage | None = None):
    from audit.engine.checkers.ocr_visual_facts import OcrImage

    images, context = [], {}
    with fitz.open(audit.file_url) as document:
        if document.needs_pass or not 1 <= len(document) <= _MAX_SCOPES:
            raise VisualFactsUnavailable("原件不能完整读取，或超过十页视觉读取范围。")
        if region and (region.page > len(document) or not region.region or None in region.region):
            raise VisualFactsUnavailable("未定位原页区域。")
        pages = [region.page] if region else range(1, len(document) + 1)
        pixel_budget = min(_MAX_IMAGE_PIXELS, _MAX_TOTAL_PIXELS / len(pages))
        for number in pages:
            page = document[number - 1]
            # Mutate only this private in-memory page, never the frozen file.
            page.set_rotation(0)
            bounds = fitz.Rect(region.region) if region else page.rect
            area = bounds.width * bounds.height
            if not math.isfinite(area) or area <= 0 or not page.rect.contains(bounds):
                raise VisualFactsUnavailable("原页尺寸无效。")
            scale = min(12 if region else 2, math.sqrt(pixel_budget / area), 4096 / max(bounds.width, bounds.height))
            pixels = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=bounds, alpha=False)
            scope = f"pdf:{number}"
            images.append(
                OcrImage(
                    pixels.tobytes("png"),
                    {
                        "kind": "pdf_region",
                        "page": number,
                        "bbox": list(bounds),
                        "coordinate_system": "pdf_points_unrotated",
                        "source_sha256": digest,
                        "file_version_id": str((audit.file_metadata or {}).get("file_version_id") or audit.audit_id),
                        "scope": scope,
                        "context": True,
                        "located_region": True,
                    },
                    pixels.width,
                    pixels.height,
                )
            )
            context[scope] = printed_text(page, bounds if region else None)
    return images, context


def _raster_images(audit, digest):
    from PIL import Image

    from audit.engine.checkers.ocr_visual_facts import OcrImage

    with Image.open(audit.file_url) as image:
        if getattr(image, "n_frames", 1) != 1:
            raise VisualFactsUnavailable("多帧图像没有受支持的完整范围。")
        width, height = image.size
        if width * height > _MAX_IMAGE_PIXELS:
            raise VisualFactsUnavailable("原图像超过有界视觉读取范围。")
        image.load()
        resized = visible_rgb(image)
        resized.thumbnail((4096, 4096))
        output = BytesIO()
        resized.save(output, format="PNG")
    return [
        OcrImage(
            output.getvalue(),
            {
                "kind": "image_region",
                "scope": "image:1",
                "bbox": [0, 0, width, height],
                "coordinate_system": "image_pixels",
                "source_sha256": digest,
                "file_version_id": str((audit.file_metadata or {}).get("file_version_id") or audit.audit_id),
                "context": True,
                "located_region": True,
            },
            resized.width,
            resized.height,
        )
    ], {}


def _excel_facts(audit, fields, cache, witness, existential_fields, area: ExcelRange | None = None):
    from documents.excel.visual import ExcelRegionRenderError, has_region_graphics
    from openpyxl.utils.cell import range_boundaries

    from audit.checker_lib.excel import load_workbook
    from audit.checker_lib.visual import observe_excel_region

    key = ("directory_visual_workbook", audit.audit_id)
    if key not in cache:
        cache[key] = load_workbook(str(audit.file_url))
    workbook = cache[key]
    # The neutral region reader pins one original per cache. Keep that cache
    # local to this file version, even if the caller shares its parent cache.
    region_cache = cache.setdefault(("directory_excel_regions", audit.audit_id, str((audit.file_metadata or {}).get("file_version_id") or audit.audit_id)), {})
    sheets = [sheet for sheet in workbook.worksheets if not area or sheet.title == area.sheet]
    if not 1 <= len(sheets) <= _MAX_SCOPES:
        raise VisualFactsUnavailable("工作簿超出十个工作表的视觉读取范围。")
    selected = fields if len(sheets) == 1 else {field: description for field, description in fields.items() if field in existential_fields}
    if not selected:
        return dict.fromkeys(fields)
    readings = []
    original = Path(audit.file_url).read_bytes()
    for sheet in sheets:
        region = f"{area.start}:{area.end}" if area else sheet.calculate_dimension()
        left, top, right, bottom = range_boundaries(region)
        if (right - left + 1) * (bottom - top + 1) > 50_000:
            raise VisualFactsUnavailable("工作表区域超过有界视觉读取范围。")
        # Native labels bind the rendered image to the actual selected sheet.
        # They are context, not a claim that an image/checkbox is present.
        labels = tuple(dict.fromkeys(str(cell.value).strip()[:160] for row in sheet[region] for cell in row if isinstance(cell.value, str) and cell.value.strip()))[:32]
        if not labels:
            readings.append(dict.fromkeys(selected))
            continue
        # Cell dimensions do not include pictures, drawing shapes or old XLS
        # controls. Clear the print-area crop when their full extent is unknown.
        # The existing renderer prints the selected complete worksheet to one
        # bounded image; its original source and native range remain distinct.
        rendered_region = region
        if not area and (not original.startswith(b"PK") or has_region_graphics(original, sheet_name=sheet.title, cell_range=None)):
            rendered_region = None
        try:
            readings.append(observe_excel_region(audit, sheet, rendered_region, selected, labels, cache=region_cache, witness=witness, whole_field=True))
        except ExcelRegionRenderError as error:
            if error.code in {"region_coverage_unconfirmed", "field_text_unconfirmed", "sheet_binding_failed", "output_too_large"}:
                raise VisualFactsUnavailable("无法确认工作表的完整原件图像范围。") from error
            raise
        except ValueError as error:
            if str(error) == "Excel field did not render to one page":
                raise VisualFactsUnavailable("工作表未形成受支持的完整单页图像。") from error
            raise
    # Cross-sheet relations and universal predicates need a joint observation
    # plan, which this bounded reader does not implement. Only caller-declared
    # existential facts can combine separate worksheet observations.
    result = dict.fromkeys(fields)
    for field in selected:
        values = [reading.get(field) for reading in readings]
        if field in existential_fields and any(value is True for value in values):
            result[field] = True
        elif values and all(value is not None and value == values[0] for value in values):
            result[field] = values[0]
    return result


def read_original_visual_facts(
    audit,
    fields: dict[str, str],
    witness: Callable[..., Any],
    *,
    cache: dict,
    operation="directory_original_visual_facts",
    existential_fields: frozenset[str] = frozenset(),
    region: ExcelRange | PdfPage | None = None,
) -> dict[str, object]:
    """Read original graphics once, retaining failures and their frozen inputs.

    A single source scope supports the declared visual predicates. Across
    multiple pages/sheets, only explicit existential facts can be established;
    per-page agreement cannot establish cross-page relationships or universal
    predicates. Other fields remain unknown without model requests. DOCX image
    objects have no reliable field location, so that carrier is UNABLE.
    """
    from audit.engine.checkers.ocr_visual_facts import observe_ocr_images
    from audit.engine.rule_engine import ReadAbort

    if not fields or any(not isinstance(field, str) or not field.strip() or not isinstance(description, str) or not description.strip() for field, description in fields.items()):
        raise VisualFactsUnavailable("没有明确的视觉事实需求，不能按空范围通过。")
    if not existential_fields.issubset(fields):
        raise ValueError("Existential fields must belong to the requested visual facts")
    suffix = Path(audit.file_url).suffix.casefold()
    if suffix not in {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".xlsx", ".xlsm", ".xls"}:
        raise VisualFactsUnavailable("这份原件没有能定位的图片证据，需人工核对。")
    excel = suffix in {".xlsx", ".xlsm", ".xls"}
    excel_area = region if isinstance(region, ExcelRange) else None
    page_area = region if isinstance(region, PdfPage) else None
    if (excel_area and not excel) or (page_area and suffix != ".pdf"):
        raise VisualFactsUnavailable("读取范围与原件格式不符。")
    digest = _source_identity(audit, cache)
    policy = _policy_identity(audit, cache)
    key = (
        "directory_original_visual",
        audit.audit_id,
        str((audit.file_metadata or {}).get("file_version_id") or audit.audit_id),
        digest,
        policy,
        tuple(sorted(fields.items())),
        tuple(sorted(existential_fields)),
        region,
    )
    if key not in cache:
        sources = []

        def collect(*args, **kwargs):
            sources.append((args, kwargs))

        try:
            if excel:
                facts = _excel_facts(audit, fields, cache, collect, existential_fields, excel_area)
            else:
                facts = dict.fromkeys(fields)
                selected = fields
                if suffix == ".pdf" and region is None:
                    with fitz.open(audit.file_url) as document:
                        if document.needs_pass or not 1 <= len(document) <= _MAX_SCOPES:
                            raise VisualFactsUnavailable("原件不能完整读取，或超过十页视觉读取范围。")
                        if len(document) > 1:
                            selected = {field: description for field, description in fields.items() if field in existential_fields}
                missing = {field: description for field, description in selected.items() if facts[field] is None}
                if missing:
                    images, context = _pdf_images(audit, digest, page_area) if suffix == ".pdf" else _raster_images(audit, digest)
                    facts.update(observe_ocr_images(images, missing, collect, context_by_scope=context, request_cache=cache, any_fields=existential_fields))
            _source_identity(audit, cache)
            _policy_identity(audit, cache)
            cache[key] = facts, sources
        except ReadAbort as error:
            cache[key] = VisualFactsUnavailable(error.message) if error.status == "UNABLE" else error
        except Exception as error:
            cache[key] = error
    value = cache[key]
    if isinstance(value, Exception):
        raise value
    facts, sources = value
    for args, kwargs in sources:
        witness(*args, **kwargs)
    return dict(facts)
